# Release dispatch report: <workflow-file> at <short sha>

## Confirmed facts
- Approved SHA: <full sha>; run head SHA: <full sha> (match: yes/no)
- Run ID and URL: <id>, <url>
- Inputs: <name=value list> (verified on run: yes/no)
- Environment gate: <none / approved by whom, how>
- Conclusion: <success / failure / cancelled / still running>
- Build or version produced: <value>

## Changes made
- <dispatch made at timestamp, or no dispatch because existing run ID>
- <environment review submitted under instruction reference, if any>

## Risks
- <for example: inputs not observable on run; head moved after approval; build number reuse; mismatched run left for owner decision>

## Next actions
- <owner decisions needed, or follow-on steps such as rollout>
- <on failure: failing job and step, log reference>
