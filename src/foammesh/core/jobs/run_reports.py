"""How far a running job is, told every few seconds.

A mesher says little while it works: a Gmsh run of 102 s sent one
``job.progress`` event, so a slow run could not be told from a hung one. The
counter is the run panel's own (``core.mesh.run_progress`` reads the same
lines), and ``seconds_since_output`` grows when the program says nothing.
"""
from __future__ import annotations

#: The least time between two reports of one job.
REPORT_SECONDS = 5.0


class RunReport:
    """What one job is doing, read off the lines it prints."""

    def __init__(self, argv, stage: str, now: float):
        from foammesh.core.mesh.run_progress import RunProgress, is_mesher_job

        self._stage = stage
        self._began = self._said = now
        self._numbers = RunProgress() if is_mesher_job(argv) else None
        if self._numbers is not None:
            self._numbers.job_started(now)

    def feed(self, lines, now: float) -> None:
        self._said = now
        if self._numbers is not None:
            self._numbers.feed(lines, now)

    def read(self, now: float) -> dict:
        told = {'stage': self._stage,
                'elapsed_seconds': round(now - self._began, 1),
                'seconds_since_output': round(now - self._said, 1)}
        numbers = self._numbers
        if numbers is None:
            return told
        words = []
        stage = next((item for item in numbers.stages
                      if item.status == 'running'), None)
        if stage is not None:
            told['stage'] = stage.label
            if numbers.engine == 'snappy' and stage.iterations:
                words.append(f'iteration {stage.iterations}' + (
                    f' of {stage.total}' if stage.total else ''))
        if numbers.engine == 'gmsh':
            told['fraction'] = numbers.fraction
            words.append(numbers.message or f'{numbers.fraction:.0%}')
        cells = numbers.current_cells()
        if cells is not None:
            told['cells'] = cells
            words.append(f'{cells:,} cells')
        if words:
            told['counter'] = ' · '.join(words)
        left = numbers.eta(now)
        if left is not None:
            told['seconds_left'] = round(left, 1)
        return told
