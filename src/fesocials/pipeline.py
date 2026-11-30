from __future__ import annotations

import time
from dataclasses import replace

from fesocials.errors import SkipSource, SourceFailure
from fesocials.models import RunReport, Signal


def merge_signals(signals: list[Signal]) -> list[Signal]:
    merged: dict[str, Signal] = {}
    for signal in signals:
        key = signal.fingerprint
        current = merged.get(key)
        if current is None:
            merged[key] = signal
            continue
        topics = tuple(dict.fromkeys((*current.topic_ids, *signal.topic_ids)))
        chosen = signal if len(signal.body) > len(current.body) else current
        merged[key] = replace(chosen, topic_ids=topics)
    return list(merged.values())


def execute(config, sources, store, client_factory=None) -> list[RunReport]:
    if client_factory is None:
        from fesocials.http import Client

        client_factory = Client
    reports: list[RunReport] = []
    with client_factory() as client:
        for source in sources:
            try:
                outcome = source.collect(config, client)
            except SkipSource as exc:
                reports.append(RunReport(source=source.name, note=str(exc)))
                continue
            except SourceFailure as exc:
                reports.append(RunReport(source=source.name, error=str(exc)))
                continue
            except Exception as exc:
                reports.append(RunReport(source=source.name, error=f"{type(exc).__name__}: {exc}"))
                continue
            signals = merge_signals(outcome.signals)
            new, refreshed = store.ingest(signals)
            reports.append(
                RunReport(
                    source=source.name,
                    new=new,
                    refreshed=refreshed,
                    warnings=list(outcome.warnings),
                )
            )
    return reports


def pause(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)
