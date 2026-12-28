#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DP-9458. The long lists of an answer, in short.

A mesh run answered every element below a limit (up to 1000 for each metric,
and the governing one's again beside them), and a prepared geometry every
record of every group. A client reads the counts and the worst; ``detail:
true`` with an operation's parameters asks for all of it. The window's own
results are not shortened.
"""
from __future__ import annotations

WORST = 5
FULL_LIST = 'foammesh/quality/mesh-quality.json'
HOW = 'Send detail: true for all of it.'
DETAIL_HELP = ('true: the whole answer. Left out, the elements below a '
               f'quality limit are their count and the worst {WORST}, and a '
               'group manifest is the name, the kind and the number of faces '
               'of each group. A run\'s manifest leaves out what the answer '
               'says beside it, its launch script and its list of entities.')
#: The longest word of a command line and the longest list of entities said.
LONGEST_WORD = 400
MOST_ENTITIES = 20


def _worst(rows: list) -> list:
    """The *WORST* rows; a lower value is a worse element in every measure
    the Gmsh gate knows."""
    if all(isinstance(row, dict) and isinstance(row.get('value'), (int, float))
           for row in rows):
        rows = sorted(rows, key=lambda row: row['value'])
    return rows[:WORST]


def _groups(manifest: dict) -> dict:
    groups = [group for group in manifest.get('groups') or ()
              if isinstance(group, dict)]
    short = {
        'groups': [{'patch_uuid': group.get('patch_uuid'),
                    'name': group.get('display_name')
                    or group.get('solver_name'),
                    'kind': group.get('category'),
                    'faces': len(group.get('source_refs') or ())}
                   for group in groups],
        'regions': [{'name': region.get('display_name')
                     or region.get('solver_name'),
                     'kind': region.get('region_type')}
                    for region in manifest.get('regions') or ()
                    if isinstance(region, dict)],
        'shortened': HOW}
    if manifest.get('prepared_revision_id'):
        short['prepared_revision_id'] = manifest['prepared_revision_id']
    return short


def _manifest(manifest: dict, beside: dict) -> dict:
    """A run's manifest without what the answer says beside it."""
    left = [key for key in ('quality_verdict', 'quality_report')
            if manifest.get(key) and manifest[key] == beside.get(key)]
    made = brief({key: value for key, value in manifest.items()
                  if key not in left})
    if left:
        made['leftOut'] = {'said_beside': left, 'how': HOW}
    return made


def brief(answer):
    """*answer* with its long lists shortened; nothing given is changed."""
    if isinstance(answer, (list, tuple)):
        return [brief(item) for item in answer]
    if not isinstance(answer, dict):
        return answer
    made = {}
    for key, value in answer.items():
        if (key == 'offending' and isinstance(value, (list, tuple))
                and len(value) > WORST):
            made[key] = _worst(list(value))
            made['offendingCount'] = len(value)
            made['offendingFullList'] = f'{FULL_LIST} in the case. {HOW}'
        elif (key == 'group_manifest' and isinstance(value, dict)
              and value.get('groups') is not None):
            made[key] = _groups(value)
        elif key == 'run_manifest' and isinstance(value, dict):
            made[key] = _manifest(value, answer)
        elif key == 'argv' and isinstance(value, (list, tuple)):
            made[key] = [
                f'({len(word)} characters. {HOW})'
                if isinstance(word, str) and len(word) > LONGEST_WORD
                else word for word in value]
        elif (key == 'entities' and isinstance(value, (list, tuple))
              and len(value) > MOST_ENTITIES and 'mapping_status' in answer):
            made['entitiesCount'] = len(value)
            made['entitiesFullList'] = HOW
        else:
            made[key] = brief(value)
    return made
