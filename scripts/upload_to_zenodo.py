#!/usr/bin/env python
"""Upload JSON databases to Zenodo.

To Use
------
You must set / export two environment variables for access to Zenodo;

```
export ZENODO_TOKEN_PROD=<PRIMARY_TOKEN>
export ZENODO_TOKEN_DEV=<SANDBOX_TOKEN>
```

Note: This script will yell loudly if the requested token is unset.

Now, you can then upload the sample data to the development site:
```
$ ./scripts/upload_to_zenodo.py \
    data/proceedings.json \
    data/conferences.json \
    uploaded-proceedings.json \
    --stage dev \
    --max_items 10
```

Resuming
--------
Progress is recorded, one line per step, in a state file next to the output
(`<output_file>.state.jsonl`, or `--state_file`). If a run stops for any
reason, run the exact same command again: papers already published are not
uploaded again, and a paper that was interrupted is reconciled first (its
record is checked on Zenodo; if it was published, its DOI is kept; if it is
still an unpublished draft, the draft is deleted and the paper is redone).
Keep the state file until the output has been checked and committed.

Papers are processed one at a time so the state file stays consistent.

For testing resume, ZEN_CRASH_TEST=<step>:<n> stops the run on the n-th paper
of this run, where <step> is one of after_create, after_upload, after_publish.
"""
import argparse
import io
import json
import os
import random
import sys
import zen.api
import zen.models


def paper_key(paper):
    '''Stable identity of a paper across runs: the PDF file name of its
    original `ee` link (e.g. 000073.pdf).'''
    return paper['ee'].split('/')[-1]


class StateLog(object):
    '''Append-only JSON-lines log of upload progress.'''

    def __init__(self, path, stage):
        self.path = path
        self.stage = stage
        self.created = {}   # key -> zenodo id, for papers not yet done
        self.done = {}      # key -> updated paper record
        if os.path.exists(path):
            with open(path) as fh:
                for n, line in enumerate(fh, 1):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        # A crash while writing can only damage the last line.
                        print(f"[state] ignoring unreadable line {n} of {path}")
                        continue
                    if event['stage'] != stage:
                        raise SystemExit(
                            f"State file {path} belongs to stage "
                            f"'{event['stage']}', not '{stage}'. Use another output file.")
                    if event['event'] == 'created':
                        self.created[event['key']] = event['zenodo_id']
                    elif event['event'] == 'done':
                        self.done[event['key']] = event['paper']
                        self.created.pop(event['key'], None)
                    elif event['event'] == 'discarded':
                        self.created.pop(event['key'], None)

    def write(self, **event):
        event['stage'] = self.stage
        with open(self.path, 'a') as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + '\n')
            fh.flush()
            os.fsync(fh.fileno())
        if event['event'] == 'created':
            self.created[event['key']] = event['zenodo_id']
        elif event['event'] == 'done':
            self.done[event['key']] = event['paper']
            self.created.pop(event['key'], None)
        elif event['event'] == 'discarded':
            self.created.pop(event['key'], None)


def _crash_test(step, count):
    spec = os.environ.get('ZEN_CRASH_TEST')
    if spec:
        want_step, want_n = spec.split(':')
        if want_step == step and int(want_n) == count:
            raise SystemExit(f"ZEN_CRASH_TEST: simulated stop {step} on paper {count} of this run")


def _finish(ismir_paper, zid, deposition):
    '''Fill in the Zenodo fields of a paper from a published deposition.'''
    ismir_paper['ee'] = f'https://zenodo.org/record/{zid}/files/{ismir_paper["ee"].split("/")[-1]}'
    ismir_paper.update(doi=deposition['doi'],
                       url=deposition['doi_url'],
                       zenodo_id=zid)
    return ismir_paper


def upload(ismir_paper, conferences, state, count, stage=zen.DEV):
    """Upload a file / metadata pair to a Zenodo stage, recording progress.

    Parameters
    ----------
    ismir_paper : dict
        ISMIR paper record.

    conferences : dict of zen.models.IsmirConference
        Conference metadata.

    state : StateLog
        Progress log; updated after every step that changes Zenodo.

    count : int
        Position of this paper in the current run (for ZEN_CRASH_TEST).

    stage : str
        One of [dev, prod]; defines the deployment area to use.

    Returns
    -------
    updated_paper : zen.models.IsmirPaper
        An updated ISMIR paper object.
    """
    key = paper_key(ismir_paper)
    ismir_paper = zen.models.IsmirPaper(**ismir_paper)
    conf = zen.models.IsmirConference(**conferences[ismir_paper['year']])

    if ismir_paper['zenodo_id']:
        raise SystemExit(f"{key} already has a Zenodo id ({ismir_paper['zenodo_id']}); "
                         "this script only creates new records.")

    # Download and verify the PDF before touching Zenodo, so a bad download
    # does not leave an empty draft behind.
    pdf = zen.api.download_verified_pdf(ismir_paper['ee'])

    zid = zen.create_id(stage=stage)
    state.write(event='created', key=key, zenodo_id=zid)
    _crash_test('after_create', count)

    zen.upload_file(zid, ismir_paper['ee'], fp=io.BytesIO(pdf), stage=stage)
    _crash_test('after_upload', count)

    zenodo_meta = zen.models.merge(
        zen.models.Zenodo, ismir_paper, conf,
        creators=zen.models.author_to_creators(ismir_paper['author']),
        partof_pages=ismir_paper['pages'],
        description=ismir_paper['abstract'])

    zen.update_metadata(zid, zenodo_meta.dropna(), stage=stage)
    publish_response = zen.publish(zid, stage=stage)
    _crash_test('after_publish', count)

    _finish(ismir_paper, zid, publish_response)
    state.write(event='done', key=key, zenodo_id=zid, paper=dict(ismir_paper))
    return ismir_paper


def reconcile(paper, state, stage):
    '''Settle a paper whose last run stopped between creating its Zenodo
    record and recording it as done.'''
    key = paper_key(paper)
    zid = state.created[key]
    deposition = zen.api.get(zid, stage=stage)
    if deposition.get('submitted'):
        # Published (the stop came after publishing): keep its DOI.
        ismir_paper = _finish(zen.models.IsmirPaper(**paper), zid, deposition)
        state.write(event='done', key=key, zenodo_id=zid, paper=dict(ismir_paper),
                    note='recovered after interruption')
        print(f"[resume] {key}: record {zid} was already published ({deposition['doi']}); kept")
    else:
        # Still a draft: no DOI is registered yet, so delete it and redo the paper.
        zen.api.delete_draft(zid, stage=stage)
        state.write(event='discarded', key=key, zenodo_id=zid)
        print(f"[resume] {key}: unpublished draft {zid} deleted; will upload again")


if __name__ == '__main__':
    import logging
    logging.basicConfig(level=logging.DEBUG)
    # urllib3 debug lines print request URLs, which carry the Zenodo access token.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)

    # Inputs
    parser.add_argument("proceedings",
                        metavar="proceedings", type=str,
                        help="Path to JSON proceedings records.")
    parser.add_argument("conferences",
                        metavar="conferences", type=str,
                        help="Path to a JSON file of conference metadata.")
    parser.add_argument("output_file",
                        metavar="output_file", type=str,
                        help="Path to an output JSON file for writing updated records.")
    parser.add_argument("--stage",
                        metavar="stage", type=str, default=zen.DEV,
                        help="Stage to execute.")
    parser.add_argument("--state_file",
                        metavar="state_file", type=str, default=None,
                        help="Progress log used to resume (default: <output_file>.state.jsonl).")
    parser.add_argument("--num_cpus",
                        metavar="num_cpus", type=int, default=1,
                        help="Ignored: papers are uploaded one at a time so runs can resume.")
    parser.add_argument("--verbose",
                        metavar="verbose", type=int, default=0,
                        help="Ignored (kept for compatibility).")
    parser.add_argument("--max_items",
                        metavar="max_items", type=int, default=None,
                        help="Maximum number of new items to upload in this run.")
    args = parser.parse_args()
    if args.stage not in (zen.DEV, zen.PROD):
        raise SystemExit(f"Unknown stage '{args.stage}'")

    proceedings = json.load(open(args.proceedings, encoding='utf-8'))
    conferences = json.load(open(args.conferences, encoding='utf-8'))
    keys = [paper_key(p) for p in proceedings]
    if len(set(keys)) != len(keys):
        raise SystemExit("Two papers share the same PDF file name; cannot track progress.")

    state = StateLog(args.state_file or args.output_file + '.state.jsonl', args.stage)
    unknown = (set(state.done) | set(state.created)) - set(keys)
    if unknown:
        raise SystemExit(f"State file lists papers not in the input: {sorted(unknown)[:5]}")

    print(f"[state] {state.path}: {len(state.done)} done, "
          f"{len(state.created)} interrupted, {len(keys) - len(state.done)} remaining")

    # 1. Settle papers interrupted in an earlier run.
    for paper in proceedings:
        if paper_key(paper) in state.created:
            reconcile(paper, state, args.stage)

    # 2. Upload the rest.
    pending = [p for p in proceedings if paper_key(p) not in state.done]
    if args.max_items is not None:
        random.shuffle(pending)
        pending = pending[:args.max_items]

    def write_output():
        results = [state.done[k] for k in keys if k in state.done]
        with open(args.output_file, 'w', encoding='utf-8') as fp:
            json.dump(results, fp, indent=2)
        return len(results)

    try:
        for count, paper in enumerate(pending, 1):
            result = upload(paper, conferences, state, count, stage=args.stage)
            print(f"[{count}/{len(pending)}] {paper_key(paper)} -> {result['doi']}")
    finally:
        n = write_output()
        remaining = len(keys) - n
        print(f"[state] wrote {n} published paper(s) to {args.output_file}; "
              f"{remaining} of {len(keys)} not yet published.")
        if remaining and sys.exc_info()[0] is not None:
            print("[state] The run stopped early. Run the same command again to resume.")
