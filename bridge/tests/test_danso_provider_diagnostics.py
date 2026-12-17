"""Strict body-free native provider diagnostic contract."""
import json
import unittest

from telegram_bot.core.danso_worker import _failure, provider_rate_limit_retry_after


class ProviderDiagnostics(unittest.TestCase):
    def failure(self, record, category='provider', code=3):
        base = 'DANSO_ERROR=' + json.dumps({
            'version': 1, 'category': category, 'exit_code': code}) + '\n'
        return _failure((base + record + '\nPRIVATE_BODY https://private.invalid').encode(), code)

    def test_valid_closed_reasons_and_http_status(self):
        for reason in ('invalid_json', 'response_too_large', 'stream_ended',
                       'invalid_stream', 'unsupported_stream_event', 'response_failed',
                       'response_incomplete', 'response_error'):
            record = 'DANSO_PROVIDER=' + json.dumps({
                'version': 1, 'reason': reason, 'http_status': None})
            event = self.failure(record)
            self.assertIn('reason=' + reason, event.message)
            self.assertNotIn('http_status=', event.message)
            self.assertNotIn('PRIVATE', event.message)
        for status in (101, 302, 401, 403, 429, 500, 999):
            event = self.failure('DANSO_PROVIDER=' + json.dumps({
                'version': 1, 'reason': 'http_status', 'http_status': status}))
            self.assertIn(f'reason=http_status, http_status={status}', event.message)
            self.assertIn('No automatic replay.', event.message)

    def test_malformed_records_and_wrong_categories_do_not_leak(self):
        valid = {'version': 1, 'reason': 'http_status', 'http_status': 429}
        malformed = [None, [], {}, {**valid, 'version': True},
                     {**valid, 'reason': []}, {**valid, 'reason': 'PRIVATE'},
                     {**valid, 'extra': 'PRIVATE'}, {**valid, 'http_status': True},
                     {**valid, 'http_status': 'PRIVATE'}, {**valid, 'http_status': 99},
                     {**valid, 'http_status': 1000}, {**valid, 'http_status': 200},
                     {**valid, 'http_status': 299}, {**valid, 'http_status': None},
                     {**valid, 'reason': 'invalid_stream'}]
        records = ['DANSO_PROVIDER=' + json.dumps(value) for value in malformed]
        line = 'DANSO_PROVIDER=' + json.dumps(valid)
        records += [line + '\n' + line, 'DANSO_PROVIDER={',
                    'DANSO_PROVIDER={"version":1,"reason":"http_status","http_status":401,"http_status":429}']
        for record in records:
            with self.subTest(record=record):
                event = self.failure(record)
                self.assertEqual(event.code, 'danso_provider')
                self.assertNotIn('reason=', event.message)
                self.assertNotIn('PRIVATE', event.message)
        for category, code in [('provider', 2), ('provider_timeout', 3), ('session', 3),
                               ('run_timeout', 124), ('UNKNOWN', 3)]:
            self.assertNotIn('reason=', self.failure(line, category, code).message)
        self.assertNotIn('reason=', self.failure('').message)

    def test_current_native_schema_preserves_diagnostics(self):
        for reason, status in [('http_status', 429), ('http_status', 401),
                               ('http_status', 503), ('invalid_json', None)]:
            record = {'version': 1, 'reason': reason, 'http_status': status,
                      'output_tokens_max': None}
            event = self.failure('DANSO_PROVIDER=' + json.dumps(record))
            self.assertIn('reason=' + reason, event.message)
            if status is not None:
                self.assertIn('http_status=' + str(status), event.message)

    def test_output_cap_is_bounded_and_reason_specific(self):
        valid = {'version': 1, 'reason': 'max_tokens', 'http_status': None,
                 'output_tokens_max': 8192}
        event = self.failure('DANSO_PROVIDER=' + json.dumps(valid))
        self.assertIn('reason=max_tokens, output_tokens_max=8192', event.message)
        malformed = [{**valid, 'output_tokens_max': cap}
                     for cap in (None, True, 0, -1, 2**32, 'PRIVATE', [])]
        malformed += [{**valid, 'http_status': 429},
                      {**valid, 'reason': 'invalid_json'},
                      {**valid, 'extra': 'PRIVATE'},
                      {k: v for k, v in valid.items() if k != 'output_tokens_max'}]
        for record in malformed:
            with self.subTest(record=record):
                message = self.failure('DANSO_PROVIDER=' + json.dumps(record)).message
                self.assertNotIn('reason=', message)
                self.assertNotIn('PRIVATE', message)

    def test_zai_http_extension_requires_matching_primary(self):
        primary = 'DANSO_PROVIDER=' + json.dumps({
            'version': 1, 'reason': 'http_status', 'http_status': 429,
            'output_tokens_max': None})
        valid = {'version': 1, 'provider': 'zai', 'http_status': 429,
                 'provider_code': 1305, 'retry_after_seconds': 120}
        def message(value, prefix=primary):
            return self.failure(prefix + '\nDANSO_HTTP=' + json.dumps(value)).message
        self.assertIn('zai_code=1305, retry_after_seconds=120', message(valid))
        self.assertNotIn('zai_code=', message(valid, ''))
        bad = [{**valid, 'version': True}, {**valid, 'provider': 'PRIVATE'},
               {**valid, 'http_status': 503}, {**valid, 'provider_code': True},
               {**valid, 'provider_code': '1305'}, {**valid, 'provider_code': 9999},
               {**valid, 'provider_code': 1312}, {**valid, 'retry_after_seconds': -1},
               {**valid, 'retry_after_seconds': 86401}, {**valid, 'retry_after_seconds': True},
               {**valid, 'extra': 'PRIVATE'}]
        for value in bad:
            with self.subTest(value=value):
                result = message(value)
                self.assertIn('http_status=429', result)
                self.assertNotIn('zai_code=', result)
                self.assertNotIn('zai_hint=', result)
                self.assertNotIn('PRIVATE', result)
        duplicate = primary + '\n' + '\n'.join(['DANSO_HTTP=' + json.dumps(valid)] * 2)
        self.assertNotIn('zai_code=', self.failure(duplicate).message)
        for delay in (None, 0, 86400):
            self.assertIn('zai_code=1305', message({**valid, 'retry_after_seconds': delay}))

    def test_zai_quota_code_groups_render_user_hints(self):
        primary = 'DANSO_PROVIDER=' + json.dumps({
            'version': 1, 'reason': 'http_status', 'http_status': 429,
            'output_tokens_max': None})

        def message(code):
            http = {'version': 1, 'provider': 'zai', 'http_status': 429,
                    'provider_code': code, 'retry_after_seconds': None}
            return self.failure(primary + '\nDANSO_HTTP=' + json.dumps(http)).message

        window = {1308: 'usage window limit reached',
                  1310: 'weekly/monthly limit reached',
                  1316: '5-hour window limit reached', 1318: '5-hour window limit reached',
                  1320: '5-hour window limit reached',
                  1317: '7-day window limit reached', 1319: '7-day window limit reached',
                  1321: '7-day window limit reached'}
        account = {1113: 'recharge or buy a resource package',
                   1309: 'renew the expired subscription',
                   1311: 'use a model the plan covers',
                   1313: 'submit the fair-usage restore request',
                   1314: 'contact the enterprise administrator',
                   1315: 'use a key that matches the product type'}
        for code, phrase in window.items():
            with self.subTest(code=code):
                result = message(code)
                self.assertIn(f'zai_code={code}, zai_hint={phrase}', result)
                self.assertIn('wait', result)
        for code, phrase in account.items():
            with self.subTest(code=code):
                result = message(code)
                self.assertIn(f'zai_code={code}, zai_hint=account action required: {phrase}',
                              result)
                self.assertIn('waiting will not clear it', result)
        for code in (None, 1302, 1305):
            with self.subTest(code=code):
                result = message(code)
                self.assertNotIn('zai_hint=', result)
                self.assertIn('No automatic replay.', result)


class HttpLimitsDiagnostics(unittest.TestCase):
    """danso #252: DANSO_HTTP_LIMITS tells our key's 429 from provider overload."""

    LIMITS = {'version': 1, 'provider': 'glm-compatible', 'http_status': 429,
              'rate_limit_scope': 'provider', 'remaining_requests': 195,
              'remaining_tokens': 3900000, 'reset_requests': 1797470497865,
              'remaining_error_budget': 48}
    HTTP = {'version': 1, 'provider': 'zai', 'http_status': 429,
            'provider_code': None, 'retry_after_seconds': 30}

    def message(self, limits, status=429, http=None, category='provider', code=3, extra=''):
        lines = ['DANSO_ERROR=' + json.dumps({'version': 1, 'category': category, 'exit_code': code}),
                 'DANSO_PROVIDER=' + json.dumps({'version': 1, 'reason': 'http_status',
                                                 'http_status': status, 'output_tokens_max': None}),
                 'DANSO_HTTP=' + json.dumps(http or {**self.HTTP, 'http_status': status})]
        if limits is not None:
            lines.append('DANSO_HTTP_LIMITS=' + json.dumps(limits))
        lines += [extra, 'PRIVATE_BODY https://private.invalid']
        return _failure('\n'.join(lines).encode(), code).message

    def test_provider_scope_renders_counters_and_keeps_retry_parsing(self):
        message = self.message(self.LIMITS)
        self.assertIn(
            'http_status=429, retry_after_seconds=30, glm_host=glm-compatible, '
            'rate_limit_scope=provider, remaining_requests=195, remaining_tokens=3900000, '
            'remaining_error_budget=48, rate_limit_hint=the provider refused while our key '
            'still had room; provider overload and not our limit. ', message)
        # The uninterpreted provider timestamp is validated but never shown.
        self.assertNotIn('1797470497865', message)
        self.assertNotIn('PRIVATE', message)
        # #3194 still reads the provider's wait from the same message.
        self.assertEqual(provider_rate_limit_retry_after(message), 30)

    def test_key_and_unknown_scopes(self):
        key = self.message({**self.LIMITS, 'rate_limit_scope': 'key', 'remaining_requests': 0})
        self.assertIn('rate_limit_scope=key, remaining_requests=0, ', key)
        self.assertIn('rate_limit_hint=our key or account limit is used up', key)
        bare = {**self.LIMITS, 'provider': 'zai', 'rate_limit_scope': 'unknown',
                'remaining_requests': None, 'remaining_tokens': None,
                'reset_requests': None, 'remaining_error_budget': None}
        unknown = self.message(bare)
        self.assertIn('glm_host=zai, rate_limit_scope=unknown. ', unknown)
        self.assertNotIn('rate_limit_hint=', unknown)

    def test_non_429_carries_counters_without_scope(self):
        message = self.message({**self.LIMITS, 'http_status': 503, 'rate_limit_scope': None},
                               status=503)
        self.assertIn('http_status=503, retry_after_seconds=30, glm_host=glm-compatible, '
                      'remaining_requests=195, ', message)
        self.assertNotIn('rate_limit_scope=', message)
        # A scope on anything but a 429 breaks the danso contract.
        self.assertNotIn('glm_host=', self.message({**self.LIMITS, 'http_status': 503}, status=503))

    def test_malformed_or_mismatched_records_are_ignored(self):
        bad = [{**self.LIMITS, 'version': True}, {**self.LIMITS, 'version': 2},
               {**self.LIMITS, 'provider': 'PRIVATE'}, {**self.LIMITS, 'provider': ['zai']},
               {**self.LIMITS, 'http_status': 503}, {**self.LIMITS, 'http_status': '429'},
               {**self.LIMITS, 'rate_limit_scope': 'PRIVATE'}, {**self.LIMITS, 'rate_limit_scope': None},
               {**self.LIMITS, 'rate_limit_scope': ['key']}, {**self.LIMITS, 'rate_limit_scope': True},
               {**self.LIMITS, 'remaining_requests': True}, {**self.LIMITS, 'remaining_requests': -1},
               {**self.LIMITS, 'remaining_tokens': 10**12 + 1}, {**self.LIMITS, 'remaining_error_budget': '48'},
               {**self.LIMITS, 'reset_requests': 10**14 + 1}, {**self.LIMITS, 'reset_requests': 1.5},
               {**self.LIMITS, 'extra': 'PRIVATE'},
               {k: v for k, v in self.LIMITS.items() if k != 'reset_requests'}]
        for value in bad:
            with self.subTest(value=value):
                message = self.message(value)
                self.assertIn('http_status=429, retry_after_seconds=30. ', message)
                self.assertNotIn('glm_host=', message)
                self.assertNotIn('PRIVATE', message)
        line = 'DANSO_HTTP_LIMITS=' + json.dumps(self.LIMITS)
        self.assertNotIn('glm_host=', self.message(self.LIMITS, extra=line))
        self.assertNotIn('glm_host=', self.message(None, extra='DANSO_HTTP_LIMITS={'))
        for category, code in [('provider', 2), ('provider_timeout', 3), ('session', 3)]:
            self.assertNotIn('glm_host=', self.message(self.LIMITS, category=category, code=code))
