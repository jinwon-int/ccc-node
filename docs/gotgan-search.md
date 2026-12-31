# gotgan search (schema 2)

How `claude/hooks/nunchi/gotgan.py` finds a past conversation, why it works
this way, and how to measure a change (#3294). Installing and scheduling it is
in [memory.md](memory.md#managed-gotgan-refresh-2331-p3-2).

## What is stored

- One row per user or assistant message. Tool calls, tool results, hidden
  reasoning and harness text are not stored.
- A message longer than 2,000 characters is stored in pieces, cut at a
  paragraph, line or word end. Schema 1 kept the first 4,000 characters: worker
  sessions that carry a whole review packet kept 22% of their text.
- Two FTS5 indexes over the same tokens: one row per message (`tok`) and one
  row per conversation (`stok`). Both are contentless, so the text is stored
  once. A store takes about half the space schema 1 needed.

Tokens are Hangul character bigrams, identifiers (`ccc-node#2331`), and the
parts of identifiers (`ccc`, `node`, `2331`). They go into one index, so a
Korean word and a PR number in the same question add up in one score.

## Danso conversations (#3339)

`gotgan.py index danso <state-dir>` reads the journal folders below the state
folder and nothing else in it: `journals`, `chatgpt-journals`, `glm-journals`,
and with audience-scoped memory `<that>-audience/<scope>/`. Tool output, hidden
reasoning, task state and compaction summaries are not stored.

The scope of a journal (`shared` or `private-<id>`) is stored with each message.
A search or `show` started by a Danso session answers from its own scope:

| Caller | Sees |
|---|---|
| a private room | its own talk, and talk stored without a scope |
| the shared scope | shared talk |
| a Danso session without scopes, or any other caller | everything |

Danso gives its tools only `PATH` and `HOME`, so gotgan finds the caller by
walking up its parent processes to `danso ... --session <journal>`. The same
path tells which conversation is asking, so the part of it that is still in
context is left out, as for Claude and Codex. A command that has left the
process tree of its session (a systemd unit, for example) counts as "any other
caller". Such a caller can name one room with `GOTGAN_ROOM=<scope>`; the weekly
bench does so when it grades a room. A danso session keeps its own room whatever
the variable says.

This keeps rooms apart in the answers. It is not an access control: a tool that
runs on the host can open the store and the journals directly.

## How a search ranks

1. Look up the rarest tokens of the question, at most 12, and only while they
   match at most 3,000 messages together. This bound keeps the time of a search
   flat as the store grows.
2. Score the best 100 messages by the sum of
   - BM25 of the message, scaled to 0..1,
   - BM25 of its conversation, scaled to 0..1,
   - 1.5 x the share of the question's words the message holds, weighted by
     rarity. A Hangul word also counts without its particle; a commit id counts
     in its longer and shorter forms,
   - 1.0 x the share of those words found within 120 characters of each other,
     when at least two are (#3328).
3. Drop messages that hold no whole word of the question. Bigrams alone would
   let 「답변」 answer a question about 「합성답변」.
4. Fold near-copies, and give one conversation at most two places.

Standard library only. Unless a node opts in to the [vector score](#vector-score-3326-optional),
there is no model to load and no server to reach.

`nunchi.py dialectic` gets six excerpts of up to 500 characters, about as much
text as MemPalace passes on. The prompt asks the question again after the
excerpts. Without that, an excerpt ending in an old question was answered
instead of the real one in 9 of 12 runs; with it, in 0 of 12.

The search command shows 900 characters of each message (#3326). It was 300,
which often cut off the part that holds the answer. Measured on one node with
268 questions about past conversations: a model reads the five results of one
word search, may open two of them in full, and answers.

| Characters shown | Right answers | Had to open a message | Characters read in all |
|---|---|---|---|
| 300 | 70.9% | 45% | 2,364 |
| 600 | 72.0% | 32% | 3,355 |
| 900 | 73.5% | 22% | 4,298 |
| 1,500 | 73.5% | 12% | 5,835 |

From 300 to 900 the right answers rise by 2.6 points (95% interval 0.5 to 5.1).
1,500 saves more openings but adds text to every search and no right answers.
`--width N` sets another length. `dialectic` keeps its 500: there 1,000 made no
difference (see the table of ideas below).

## Narrowing a search, and reading on (#3328)

```bash
G=~/.claude/hooks/nunchi/gotgan.py
python3 $G search "<words>" -n 5 --since 1w --role user
python3 $G search "<words>" --since 2026-12-01 --until 2026-12-07
python3 $G show 5071              # two messages before, four after
python3 $G show 5071 -B 10 -A 20
```

- `--since` and `--until` take a date, `today`, `yesterday`, or a time ago
  (`12h`, `2d`, `1w`). A date is a day of the machine's clock, and `--until`
  counts it to its end. Results show the same local date.
- The filters apply before anything is ranked. A schema 1 store refuses them.
- Every result starts with its number. `show` prints that message and its
  neighbours from the same transcript, personal numbers masked. A transcript
  that was rewritten and read again gets new numbers.

## Asking in several wordings (#3401)

The index looks for the words of the question. Someone who remembers a matter
only vaguely uses other words than the conversation did. The agent that calls
the search can guess those words, so it can pass them along:

```bash
python3 $G search "<the question, or its words>" -n 5            # first, as before
python3 $G search "<the question>" -n 5 \
  --also "<other words>" --also "<the technical term>" --also "<the English name>"
python3 $G search "<the question>" --also "<other words>" --since 2w   # "around last week"
```

- Every wording is searched with the same filters, and the scores of a message
  are added up. A message several wordings point at rises.
- The best hit of the question as asked stays first. The rules for near-copies
  and for two places per conversation apply to the merged list.
- The vector score, where a node has it, is taken for the question only.
- Search once without `--also`. Use it when that finds nothing useful. For a
  question with the right words it adds nothing.
- Turn "around last week" into `--since 2w`, "early December" into `--since` and
  `--until`. Leave room at both ends. When nothing fits, widen the range before
  concluding that there is no record: a wrong range hides the message for good.

### Measured (2027-01-01)

Three nodes with 35,709 to 45,146 messages, none of them used to choose the
method. A model wrote a vague and a clear question for each sampled message and
four other wordings per question, on the node itself. A hit is that very message,
not only its conversation. No vectors. The method was fixed before this run.

| | 360 vague: first | top 5 | 95% interval of the change | 360 clear: first | top 5 | 95% interval of the change |
|---|---|---|---|---|---|---|
| the question alone | 0.053 | 0.092 | | 0.725 | 0.903 | |
| one other wording instead | 0.056 | 0.125 | -0.003 to +0.072 | 0.442 | 0.653 | -0.300 to -0.203 |
| the question, `--also` twice | 0.053 | 0.175 | +0.056 to +0.117 | 0.725 | 0.878 | -0.053 to +0.003 |
| **the question, `--also` four times** | 0.053 | **0.200** | +0.075 to +0.144 | 0.725 | 0.889 | -0.036 to +0.008 |
| the question, one week given | 0.094 | 0.219 | +0.092 to +0.164 | 0.750 | 0.908 | 0.000 to +0.014 |
| **four times `--also`, one week given** | 0.094 | **0.389** | +0.250 to +0.344 | 0.750 | 0.906 | -0.022 to +0.028 |

- Every node gained on vague questions: 0.076 to 0.197, 0.125 to 0.242, 0.074 to
  0.157. On clear ones each lost 0.007 to 0.027.
- Asking once first and adding wordings only when the message was not in the first
  five gives 0.206 for vague and 0.919 for clear questions. That is the way
  the recall hint describes.
- The week always held the message; its middle was off by up to three days.
  Someone who remembers the wrong week gets less than this.
- Four more wordings take 77 to 129 ms (median) instead of 22 to 36 ms.
- Four of five vague questions still miss without a date. The same model wrote the
  questions and the wordings, which may flatter the method. Whether an agent
  then answers correctly was not measured.

Tried on one more node before (217 vague, 217 clear questions) and left out:

| Way to merge | Vague, top 5 (0.115 alone) | Clear, top 5 (0.903 alone) |
|---|---|---|
| Add up the scores, no place kept for the question | 0.272 | 0.843 |
| **... and keep its first hit (chosen)** | 0.276 | 0.880 |
| ... and keep its first two hits | 0.244 | 0.889 |
| Add up ranks (RRF, k = 60) | worse than adding scores | |
| One search with all the words in one line | 0.13 to 0.18 | |

## What is kept out

- Credentials are replaced before a message is stored, with the rules of
  `session_redact.py`. The upgrade also takes them out of rows schema 1 stored.
- Mobile phone, resident registration and card numbers stay in the store but
  are masked in every excerpt that leaves it, MemPalace excerpts included. A
  better search finds old personal details more easily: before this rule, one
  answer quoted a phone number from an old conversation.

## What it cannot answer

The store holds what people and agents said, not what tools printed. MemPalace
also keeps tool output, which includes Wiki pages an agent once opened. It can
therefore answer some Wiki questions, and it answers them as of the day the
page was read: asked where a server retired in September runs, it named the old
host as current. gotgan says it has no record, and the Wiki step answers.

## Measured (2026-12-22)

Known-item test: a question made from a stored fact counts as answered when the
conversation the fact came from is in the first ten results. Settings were
chosen on one half of the conversations; the table shows the other half.

| Node A, 12,553 messages | schema 1 | schema 2 |
|---|---|---|
| Six words of the fact, 509 questions: MRR / top 10 | 0.380 / 0.552 | **0.541 / 0.621** |
| Title of the fact, 294 questions | 0.250 / 0.367 | **0.313 / 0.408** |
| Spoken question written by a model, 160 questions | 0.194 / 0.338 | **0.255 / 0.350** |

The same comparison on seven more nodes (2,686 to 25,679 messages each, on
copies of their stores). None of them was used to choose a setting, and every
node improved on every line:

| Seven nodes together | schema 1 | schema 2 |
|---|---|---|
| Six words of the fact, 4,240 questions: MRR / top 10 | 0.514 / 0.703 | **0.680 / 0.782** |
| Title of the fact, 1,241 questions | 0.382 / 0.501 | **0.452 / 0.538** |

Node B holds 95,946 dialogue messages and a MemPalace with a local Jina
embedding server. All systems read the same text there.

| Node B, 238 spoken questions | MRR | top 10 | median |
|---|---|---|---|
| MemPalace + Jina, `vector` (what nunchi calls) | 0.153 | 0.319 | 101 ms |
| MemPalace + Jina, `union` | 0.185 | 0.353 | 134 ms |
| schema 1 | 0.227 | 0.391 | 18 ms |
| schema 2 | **0.237** | 0.387 | **8 ms** |

On 19 questions a person wrote about past incidents the picture is closer.
A hit is any stored text that holds the incident's own strings:

| Node B, 19 questions | first | top 5 | top 10 | MRR | median |
|---|---|---|---|---|---|
| MemPalace + Jina, `vector` (what nunchi calls) | 5 | 11 | 11 | 0.396 | 146 ms |
| MemPalace + Jina, `union` | **10** | 13 | 14 | **0.604** | 205 ms |
| schema 1 | 6 | 9 | 10 | 0.387 | 39 ms |
| schema 2 | 7 | 13 | 14 | 0.490 | **11 ms** |

So schema 2 finds as much as the best MemPalace mode but puts it first less
often. With 19 questions a difference of one or two is chance.

Speed on node B, all 194,584 MemPalace texts loaded into each store:

| | median | p95 |
|---|---|---|
| schema 1 with Jina vectors (measured 2026-12-21, every vector read per question) | 1,495 ms | 3,174 ms |
| schema 1, words only | 39 ms | 82 ms |
| schema 2 | **13 ms** | **23 ms** |

That is 115 times faster than the schema 1 mode with comparable answers. The
time barely depends on the size: 11 ms for 105,485 rows, 13 ms for 256,744.
A command-line call adds about 0.1 s to start Python.

### Words said together (2026-12-23, #3328)

Five nodes, test half only, at most three facts per conversation, the finished
code against the same code without the bonus:

| Questions | | first | top 5 | top 10 | MRR |
|---|---|---|---|---|---|
| 1,048 of six words | without | 0.532 | 0.642 | 0.667 | 0.578 |
| | **with** | 0.547 | 0.646 | 0.678 | **0.592** |
| 632 titles | without | 0.296 | 0.393 | 0.426 | 0.334 |
| | **with** | 0.299 | 0.399 | 0.430 | **0.340** |

No node got worse on either kind, and a search takes at most 3 ms longer
(median). In the comparison that chose it (750 and 535 test questions) the gain
for six words was +0.014, 95% interval +0.006 to +0.023; for titles +0.006,
-0.004 to +0.015, which may be chance.

## Whole answers (2026-12-22)

The tests above ask whether the right conversation is found. This one asks
whether a question gets an answer: `nunchi.py dialectic` on the 48 questions of
the weekly bench, then the Wiki step where nunchi has none. Five of the 48 ask
for things that do not exist; every run below refused all five.

| Node A, excerpts from | nunchi | Wiki step | no answer | answer step, median |
|---|---|---|---|---|
| schema 1 and MemPalace (`both`) | 17 | 11 | 15 | 15 s |
| **schema 2 and MemPalace (`both`)** | 16 | 14 | 13 | 14 s |
| MemPalace only | 13 | 17 | 13 | 13.5 s |
| schema 1 only | 6 | 21 | 16 | 5 s |
| **schema 2 only (`gotgan`)** | 7 | 24 | 12 | **4 s** |

| Two more nodes: nunchi / Wiki step / no answer | Node C | Node D |
|---|---|---|
| schema 1 and MemPalace, weekly run of the day before | 19 / 14 / 10, 22 s | 8 / 20 / 15, 10 s |
| **schema 2 and MemPalace** | 13 / 14 / 15, 22 s (one row failed) | 10 / 22 / 11, 9 s |
| MemPalace only | 12 / 18 / 13, 22 s | 9 / 20 / 13, 8 s (one row failed) |
| **schema 2 only** | 10 / 22 / 11, **4 s** | 6 / 25 / 12, **3 s** |

- **Answers.** On these three nodes schema 2 alone answered 94 of 129
  questions, schema 2 with MemPalace 89, MemPalace alone 89. In November
  schema 1 alone answered 84
  and made up one answer, which is why no node uses gotgan alone yet.
- **Time.** Reading excerpts takes 6.6 s with MemPalace and 0.026 s with gotgan
  (node A). `both` waits for MemPalace, so an answer gets faster only on a node
  that no longer calls it.
- **Chance.** Each row is one run, and a difference of two or three is chance.
  Node C's fall from 19 to 13 is not the new code: 18 of its questions, asked
  three times each with the old and the new code in the same minutes, got 34
  answers out of 54 from both. The model accepts the same evidence once and
  refuses it the next time.
- **MemPalace had seen the answers.** It keeps nunchi's own earlier calls: 820
  to 1,440 sessions per node, with 42 of the 43 answerable questions and the
  answers given then. On node A, 10 of the 13 questions it answered had such a
  session among their excerpts. gotgan does not store these calls, so to it a
  bench question is as new as any other. That, and the tool output described
  above, is why nunchi itself answers more with MemPalace and the Wiki step
  answers more without it.

## Tried and left out

| Idea | Result on the tuning half |
|---|---|
| Index tool calls and tool results too | MRR 0.694 → 0.656 (182 questions). They add words, not answers |
| Merge stored facts into their conversation | 0.539 → 0.540 |
| A third index over each message with its neighbours | 0.591 → 0.592 |
| Pseudo-relevance feedback | 0.539 → 0.536 at best |
| Strip Korean verb endings from the question | 0.588 → 0.581; spoken questions 0.332 → 0.328 |
| Add node aliases to the question | spoken questions 0.328 → 0.316 |
| Static vectors (model2vec potion, the schema 1 default) | 0.591 → 0.593, for a model load on every call |
| Jina v5 vectors as a fourth signal, node B | weight 1.5: spoken questions 0.237 → 0.266, six words 0.557 → 0.496. Weight 0.5: 0.237 → 0.259 and 0.557 → 0.554 |

Tried on 2026-12-23 on five nodes (#3328), test half, six words unless noted:

| Idea | MRR, 0.660 without |
|---|---|
| Excerpts of 1,000 characters instead of 500 | 24 whole answers: 7 better, 7 worse, 10 the same |
| Weaker length normalisation of the message score (b 0.3; Lnu) | 0.658; 0.659 |
| Score the candidates on every token of the question | 0.660 |
| Compare words with the spaces taken out | 0.659 |
| 300 candidates instead of 100 | 0.659 |
| Weight by speaker, another weight for the conversation, credit for other hits in the conversation | no steady gain; the last one never helped |

Jina vectors are the one idea that did help, and only for spoken questions; the
weight that helps those most hurts typed keywords. They became an option for
nodes that run an embedding server, see the next section.

## Vector score (#3326, optional)

Off by default. On a node with an embedding server a search gets one more
signal: how close a message is to the question in meaning. It finds a message
that shares no word with the question, which the word index cannot.

- `gotgan.py index` embeds every stored message, newest first, after the words
  are safe. It stops at 60% of the refresh time limit and goes on in the next
  run. Tool output is not stored, so it is not embedded either.
- A search embeds the question, takes the 1,000 messages with the most equal
  sign bits, compares those exactly, and keeps the best 100. Their cosines are
  scaled to 0..1 and count with weight 0.75. The rule that drops messages without a
  whole word of the question does not apply to them. All filters do.
- A search therefore nearly always returns something, also for a question about
  a thing that was never discussed. Whoever reads the excerpts has to say so;
  the `dialectic` prompt already does.
- The server must be on the same machine. Any other address is refused, by the
  installer and again when the setting is read.
- No answer within 2 seconds: the search uses words only. That also happens
  while the server is busy with an index run. The refresh status shows
  `vectors_state: no-answer` when an index run could not use the server.
- Each run embeds one fixed sentence and compares it with the stored one. When
  the model has changed, all vectors are dropped and made again.
- A trigger deletes a vector together with its message. Switching the option off
  keeps the vectors in the file, unused. To take them out:
  `sqlite3 gotgan.db 'DROP TRIGGER vectors_go; DROP TABLE vectors; DROP TABLE signs'`.

### Switching it on

Run a llama.cpp server with a retrieval model, then name it to the installer:

```bash
llama-server -m v5-small-retrieval-Q8_0.gguf --embedding --pooling last \
  -c 4096 -b 4096 -ub 4096 -np 1 -t 4 --host 127.0.0.1 --port 18450 --no-webui
install-nunchi.sh --apply --keep-optins --gotgan-vector-url http://127.0.0.1:18450
```

The texts are sent with the prefixes `Document: ` and `Query: ` of the Jina
retrieval models. Jina v5 weights are licensed CC BY-NC 4.0: non-commercial use
only. With these settings the server took 1.2 GB of memory at its peak and
started in 1.4 s. Four threads of the pilot node embed about 440 characters a
second: its 7,128 messages (4.0 million characters) take about 2.5 hours of
computing, spread over some ten hourly runs, and a usual day about seven minutes.
The store grows by about 1.6 KB per message.

### Measured (2026-12-23)

One node, 7,128 messages, on a copy of its store, the finished code with the
option on against the same code with it off. The two kinds of spoken question were
written by a model: one in its own words, one that also avoids the words of the
message. For them the message itself has to be found; for the others its
conversation. The weight was chosen on one half of the conversations, the table
shows the other half, scored once.

| Questions | | first | top 5 | top 10 | MRR | top 10, 95% interval of the change |
|---|---|---|---|---|---|---|
| 391 spoken | words only | 0.488 | 0.701 | 0.719 | 0.585 | |
| | **with vectors** | 0.629 | 0.826 | 0.857 | **0.720** | +0.104 to +0.173 |
| 391 spoken, other words | words only | 0.125 | 0.286 | 0.343 | 0.196 | |
| | **with vectors** | 0.202 | 0.373 | 0.425 | **0.278** | +0.058 to +0.111 |
| 343 of six words | words only | 0.729 | 0.866 | 0.921 | 0.789 | |
| | with vectors | 0.723 | 0.872 | 0.924 | 0.785 | 0.000 to +0.009 |
| 132 titles | words only | 0.735 | 0.924 | 0.970 | 0.809 | |
| | with vectors | 0.712 | 0.947 | 0.955 | 0.799 | -0.039 to 0.000 |

- The limits set beforehand were at least +0.05 in the top 10 for spoken questions
  and at most 0.01 less MRR for typed ones. Titles lost 0.00999, so that limit was
  met with nothing to spare. The 95% interval of that change is -0.046 to +0.029.
- On the tuning half weight 0.75 was the highest that kept typed questions within
  0.005 of words only. At 1.0 six words fell from 0.819 to 0.813, at 1.5 to 0.791;
  spoken questions gained little more (0.670, 0.673, 0.683).
- A search takes 169 ms (median, 95% under 300 ms) instead of 9 ms. Most of it is
  the server embedding the question; comparing takes 37 ms.
- The sign-bit pass kept 99.8% of the exact 100 closest messages.
- One node and questions written by a model: not proof for every node, nor that
  `dialectic` answers more of the weekly bench. Run that before and after
  switching a node on.

## The caller's own conversation (#3327)

The refresh runs every hour, so the conversation that asks is in the store too.
On a copy of one store it took places in the top five of 4 of 8 questions. A
search therefore leaves out what the caller still has in its context: the
messages of its own conversation after the last compaction, subagents included.
What a compaction dropped stays searchable. The conversation is known from
`CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`; without one, nothing is left out.
`gotgan.py search --own` searches everything. `gotgan-eval.py` always does, so
its numbers do not depend on who runs it.

## Upgrade and way back

The next `gotgan.py index` run (the hourly refresh) upgrades a schema 1 store in
one transaction: 1 to 25 seconds for 2,700 to 25,700 messages, phones
included, and the file is about half as large afterwards. A run that is cut short
leaves the old store, and searches keep reading it with the old ranking.
Messages schema 1 had cut are read again in full while their transcript still
exists: 77 to 232 MB on six stores, so two to four runs of 64 MiB. Each
transcript is read again whole or not at all. Until its turn comes its old rows
stay searchable, and they stay for good if the transcript expires first.
Replayed on copies of six stores until nothing was pending: no conversation was
missing and no transcript had fewer rows after any run.

The older code cannot read a schema 2 store. To go back, move `gotgan.db` away
and let the older version index again. That recovers the transcripts still on
disk, so keep a copy of the store if older conversations matter.

## Measure before changing the ranking

```bash
python3 ~/.claude/hooks/nunchi/gotgan-eval.py --split dev    # while tuning
python3 ~/.claude/hooks/nunchi/gotgan-eval.py --split test   # once, at the end
```

It reads this node's `gotgan.db` and `facts.db` and prints counts and times
only. Compare two versions on the same node. The questions reuse wording from
the stored facts, so the absolute numbers flatter any word-based search.
