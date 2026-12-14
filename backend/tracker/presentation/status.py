"""Collection status for the same snapshot as the displayed results."""
from tracker.presentation.labels import caption
from tracker.presentation.model import Column, Row, Section, Table
from tracker.presentation.navigation import Links
from tracker.presentation.values import CHECK_LABELS, cell, field, stamp, text


def data_status(collection, coverage, catalog, failure_groups=()):
    links = Links()
    rows = []
    for monitor in catalog:
        counts = coverage.get(monitor['id'], {})
        values = [text(f'{count} {CHECK_LABELS.get(status, status.replace("_", " "))}',
            href=links.condition('check:' + monitor['id'], status, monitor=monitor['id'], section='coverage'))
            for status, count in counts.items() if count]
        rows.append(Row(key=monitor['id'], cells=[cell([text(caption(monitor['title']))]),
                                                 cell(values or [text('No observations', tone='muted')])]))
    per_monitor = {}
    for group in failure_groups:
        per_monitor.setdefault(group['monitor'], []).append(group)
    for row in rows:
        reasons = per_monitor.get(row.key)
        if reasons:
            row.cells[1].lines.append([
                text(f"{group['packages']} · {group['error']}", tone='notice',
                     href=links.condition('failure:' + row.key, group['error'], monitor=row.key, section='coverage')
                     if len(group['error']) <= 100 else None)
                for group in reasons[:3]
            ])
    errors = list(dict.fromkeys(collection.get('errors', [])))
    return Section(id='data-status-content', title='Data status' + (' · Degraded' if errors else ''),
        fields=[field('Scope', text(f"All {collection['packages']} packages")),
                field('BuildService observed', stamp(collection.get('obs_updated_at'))),
                field('Versions observed', stamp(collection.get('upstream_updated_at'))),
                field('Last attempt', stamp(collection.get('last_attempt')))],
        notes=errors, table=Table(label='Collection checks across all packages',
            columns=[Column(title='Monitor'), Column(title='Checks')], rows=rows))
