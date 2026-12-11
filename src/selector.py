from collections import Counter
from pathlib import Path
import difflib
import json
import os
import re
import unicodedata
from urllib.parse import urlparse

import yaml

from channel_identity import is_technical_id
from keys import name_key

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"

CHANNELS_FILE = OUTPUT_DIR / "canonical_channels.json"
PROBE_FILE = OUTPUT_DIR / "probe_results.json"
LCN_FILE = BASE_DIR / "state" / "lcn_official.json"
SOURCES_FILE = BASE_DIR / "config" / "sources.yaml"
NAME_ALIASES_FILE = BASE_DIR / "config" / "official_name_aliases.json"
LCN_REPORT_FILE = OUTPUT_DIR / "lcn_assignment_report.json"
UNMATCHED_FILE = OUTPUT_DIR / "lcn_unmatched_report.json"
QUARANTINE_FILE = OUTPUT_DIR / "quarantine_technical_final.json"
DISPLAY_NAMES_FILE = BASE_DIR / "config" / "display_names.json"
MERGES_FILE = BASE_DIR / "config" / "editorial_merges.json"
OFFICIAL_DOMAINS_FILE = BASE_DIR / "config" / "official_domains.yaml"
PREFS_FILE = BASE_DIR / "config" / "playlist_preferences.yaml"
EXCLUDED_FILE = OUTPUT_DIR / "excluded_channels.json"
EPG_FILE = OUTPUT_DIR / "epg_sources.json"
DUPLICATE_STREAMS_FILE = OUTPUT_DIR / "lcn_duplicate_streams_removed.json"
DEDUP_REPORT_FILE = OUTPUT_DIR / "dedup_report.json"

SELECTED_FILE = OUTPUT_DIR / "selected_channels.json"
PLAYLIST_FILE = OUTPUT_DIR / "final_playlist.m3u"
PLAYLIST_FULL_FILE = OUTPUT_DIR / "final_playlist_full.m3u"

SCOPE_ORDER = {'national': 0}


def sort_text(value):
    stripped = ''.join(c for c in unicodedata.normalize('NFKD', value) if not unicodedata.combining(c))
    return stripped.casefold()


def load_official_domains(path=OFFICIAL_DOMAINS_FILE):
    if not path.exists():
        return {'margin': 0.0, 'penalty': 0.0, 'suffixes': (), 'patterns': ()}
    cfg = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    pref = cfg.get('preference', {})
    return {'margin': float(pref.get('margin', 0.0)), 'penalty': float(pref.get('penalty', 0.0)),
            'suffixes': tuple(s.lower() for s in cfg.get('suffixes', [])),
            'patterns': tuple(re.compile(p, re.I) for p in cfg.get('patterns', []))}


OFFICIAL = load_official_domains()


def is_official(url, official=None):
    official = official or OFFICIAL
    host = (urlparse(url or '').hostname or '').lower()
    return bool(host) and (any(host == s or host.endswith('.' + s) for s in official['suffixes'])
                           or any(p.search(host) for p in official['patterns']))


def rank_streams(entries, official=None):
    # flussi verificati prima, poi punteggio qualita' (compute_score del prober); l'ordine di raccolta e' lo spareggio.
    # Preferenza domini ufficiali: entro `margin` dal miglior score vince l'ufficiale; i terzi hanno `penalty` sullo score.
    official = official or OFFICIAL
    usable = [e for e in entries if e.get('url')]

    def adjusted(e):
        score = e.get('score') or 0
        return score if is_official(e['url'], official) else score * (1 - official['penalty'])

    ranked = sorted(usable, key=lambda e: (e.get('probe_status') == 'ok', adjusted(e)), reverse=True)
    verified = [e for e in ranked if e.get('probe_status') == 'ok']
    if verified and official['margin'] > 0:
        top = max(e.get('score') or 0 for e in verified)
        official_ok = [e for e in verified if is_official(e['url'], official) and (e.get('score') or 0) >= top * (1 - official['margin'])]
        if official_ok:
            first = max(official_ok, key=lambda e: e.get('score') or 0)
            ranked.remove(first)
            ranked.insert(0, first)
    return ranked


def channel_name(entries, logo_priority):
    counts = Counter(e['editorial_name'] for e in entries if e.get('editorial_name'))
    if not counts:
        return ''
    best_priority = {}
    for e in entries:
        n = e.get('editorial_name')
        if n:
            best_priority[n] = min(best_priority.get(n, 99), logo_priority.get(e.get('playlist'), 99))
    return sorted(counts, key=lambda n: (-counts[n], best_priority[n], n))[0]


def pick_logo(entries, logo_priority):
    candidates = []
    for e in entries:
        if e.get('tvg_logo'):
            candidates.append((e.get('playlist'), e['tvg_logo']))
        candidates.extend(e.get('logos', {}).items())
    candidates.sort(key=lambda c: logo_priority.get(c[0], 99))
    return candidates[0][1] if candidates else ''


GENERIC_GROUPS = {'italy', 'italia'}


def pick_epg(entries, epg_priority):
    """tvg-id e group-title dalla sorgente a priorita' EPG piu' alta; `conflict` e' True se le sorgenti divergono sul tvg-id."""
    ids, groups = [], []
    for e in entries:
        if e.get('tvg_id'):
            ids.append((e.get('playlist'), e['tvg_id']))
        ids.extend(e.get('tvg_ids', {}).items())
        if e.get('group_title'):
            groups.append((e.get('playlist'), e['group_title']))
        groups.extend(e.get('groups', {}).items())
    ids.sort(key=lambda c: epg_priority.get(c[0], 99))
    groups.sort(key=lambda c: (c[1].casefold() in GENERIC_GROUPS, epg_priority.get(c[0], 99)))
    return {'tvg_id': ids[0][1] if ids else '', 'group_title': groups[0][1] if groups else '',
            'conflict': len({v for _, v in ids}) > 1}


# --- preferenze playlist: gruppi canonici, filtri radio/regionali, ordine per gruppo ---

GROUP_ORDER = ['Rai', 'Mediaset', 'Discovery', 'Sport', 'Cinema', 'Serie & TV', 'Intrattenimento',
               'News', 'Documentari & Cultura', 'Ragazzi', 'Lifestyle & Shopping', 'Religione',
               'Pluto TV', 'Internazionali', 'Rai 3 TGR', 'Musica & Radio', 'Altri canali']
GROUP_ORDER_INDEX = {g: i for i, g in enumerate(GROUP_ORDER)}
FALLBACK_GROUP = 'Altri canali'

# sinonimi dei group-title delle sorgenti -> categoria canonica (chiavi gia' in sort_text)
GROUP_MAP = {
    'sport': 'Sport', 'sports': 'Sport', 'rakuten - sport': 'Sport',
    'film': 'Cinema', 'movies': 'Cinema', 'classics': 'Cinema',
    'adrenaline & sci-fi': 'Cinema', 'rakuten - film': 'Cinema',
    'serie': 'Serie & TV', 'series': 'Serie & TV', 'rakuten - programmi tv': 'Serie & TV', 'bingeworthy': 'Serie & TV',
    'comedy': 'Intrattenimento', 'daytime tv & games': 'Intrattenimento',
    'entertainment': 'Intrattenimento', 'reality': 'Intrattenimento',
    'rakuten - intrattenimento': 'Intrattenimento',
    'news': 'News', 'notizie': 'News', 'rakuten - notizie': 'News', 'legislative': 'News',
    'documentari': 'Documentari & Cultura', 'explore': 'Documentari & Cultura',
    'documentary': 'Documentari & Cultura', 'culture': 'Documentari & Cultura',
    'outdoor': 'Documentari & Cultura', 'travel': 'Documentari & Cultura',
    'rakuten - documentari': 'Documentari & Cultura',
    'food, home & culture': 'Lifestyle & Shopping', 'rakuten - lifestyle': 'Lifestyle & Shopping',
    'lifestyle': 'Lifestyle & Shopping', 'cooking': 'Lifestyle & Shopping',
    'rakuten - cucina': 'Lifestyle & Shopping', 'shop': 'Lifestyle & Shopping',
    'bambini e ragazzi': 'Ragazzi', 'kids & family': 'Ragazzi', 'kids': 'Ragazzi',
    'animation': 'Ragazzi', 'rakuten - bambini': 'Ragazzi',
    'rai': 'Rai', 'mediaset': 'Mediaset', 'restart mediaset': 'Mediaset', 'discovery': 'Discovery',
    'pluto': 'Pluto TV', 'religious': 'Religione', 'true crime': 'Serie & TV',
    'estero': 'Internazionali', 'global': 'Internazionali', 'en espanol': 'Internazionali',
    'radio': 'Musica & Radio', 'musica': 'Musica & Radio', 'music': 'Musica & Radio',
    'rakuten - musica': 'Musica & Radio',
    'italy': FALLBACK_GROUP, 'italia': FALLBACK_GROUP, 'undefined': FALLBACK_GROUP,
    'general': FALLBACK_GROUP, 'altre tv': FALLBACK_GROUP, 'altro': FALLBACK_GROUP,
    'dtv': FALLBACK_GROUP,
}

# override per nome (sort_text) su gruppi generici/sbagliati delle sorgenti
GROUP_NAME_OVERRIDES = {
    'la7 cinema': 'Cinema', 'k2': 'Ragazzi', 'frisbee': 'Ragazzi',
    'rtv san marino': FALLBACK_GROUP, 'san marino rtv': FALLBACK_GROUP,
}

RADIO_GROUPS = {'radio', 'musica', 'music'}
REGIONAL_GROUPS = {'regionali', 'sicilia'}
LOCAL_GROUPS = {'italy', 'undefined', 'general'}

# token radiofonici a inizio parola/token: i lookbehind evitano falsi positivi
# (Telemontecarlo, "...turtles", "Billiards")
RADIO_NAME_RES = tuple(re.compile(p) for p in (
    r'(?<![a-z0-9])radio', r'(?<![a-z0-9])rtl\s*102', r'(?<![a-z0-9])deejay(?![a-z0-9])',
    r'(?<![a-z0-9])rds(?![a-z0-9])', r'(?<![a-z0-9])r101(?![a-z0-9])',
    r'(?<![a-z0-9])m2o(?![a-z0-9])', r'(?<![a-z0-9])montecarlo(?![a-z0-9])',
    r'(?<![a-z0-9])zeta(?![a-z0-9])',
))

DEFAULT_PREFS = {'normalize_groups': False, 'sort_by_group': False, 'exclude_radio': False,
                 'regional_mode': 'off', 'exceptions': ()}


def load_playlist_preferences(path=PREFS_FILE):
    prefs = dict(DEFAULT_PREFS)
    if not path.exists():
        return prefs
    cfg = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    groups, exclude = cfg.get('groups') or {}, cfg.get('exclude') or {}
    prefs['normalize_groups'] = bool(groups.get('normalize', False))
    prefs['sort_by_group'] = bool(groups.get('sort_by_group', False))
    prefs['exclude_radio'] = bool(exclude.get('radio', False))
    prefs['regional_mode'] = str(exclude.get('regional_mode') or 'off').strip().lower()
    prefs['exceptions'] = tuple(sort_text(str(x)) for x in cfg.get('exceptions') or [])
    return prefs


def canonical_group(raw_group, name=''):
    """Categoria canonica per la playlist; i gruppi sconosciuti sono conservati."""
    sort_name = sort_text(name or '')
    if sort_name.startswith('rai 3 tgr'):
        return 'Rai 3 TGR'
    if sort_name in GROUP_NAME_OVERRIDES:
        return GROUP_NAME_OVERRIDES[sort_name]
    if sort_name.startswith('sportitalia'):
        return 'Sport'
    raw = (raw_group or '').strip()
    if not raw:
        return FALLBACK_GROUP
    mapped = []
    for segment in raw.split(';'):
        key = sort_text(segment.strip())
        if key in GROUP_MAP:
            mapped.append(GROUP_MAP[key])
    if 'Serie & TV' in mapped:
        return 'Serie & TV'
    if 'Religione' in mapped:
        return 'Religione'
    if mapped:
        return mapped[0]
    return raw


def all_source_groups(entries):
    """Tutti i group-title dichiarati dalle sorgenti per un canale (forma sort_text)."""
    groups = set()
    for e in entries:
        if e.get('group_title'):
            groups.add(sort_text(e['group_title']))
        groups.update(sort_text(g) for g in (e.get('groups') or {}).values() if g)
    return groups


# canali internazionali in Italiano nei gruppi generici: non sono TV locali
REGIONAL_KEEP_PREFIXES = ('rai italia', 'euronews')


def is_radio_group(group):
    return group.rsplit(' - ', 1)[-1] in RADIO_GROUPS


def exclusion_reason(item, entries, prefs):
    """Motivo di esclusione ('regional'/'radio') o None, secondo config/playlist_preferences.yaml."""
    groups = all_source_groups(entries)
    mode = prefs.get('regional_mode', 'off')
    if mode in ('official', 'groups', 'local'):
        if item.get('scope') not in (None, 'national'):
            return 'regional'
        if mode in ('groups', 'local') and groups & REGIONAL_GROUPS:
            return 'regional'
        if mode == 'local' and item.get('lcn') is None and groups & LOCAL_GROUPS \
                and not sort_text(item.get('name', '')).startswith(REGIONAL_KEEP_PREFIXES):
            return 'regional'
    if prefs.get('exclude_radio'):
        if sort_text(item.get('name', '')) not in prefs.get('exceptions', ()):
            if any(is_radio_group(g) for g in groups):
                return 'radio'
            text = ' ' + sort_text(f"{item.get('name', '')} {item.get('tvg_id', '')}") + ' '
            if any(rx.search(text) for rx in RADIO_NAME_RES):
                return 'radio'
    return None


def group_sort_key(item):
    return (GROUP_ORDER_INDEX.get(item.get('group_title', ''), len(GROUP_ORDER) - 1),
            item.get('lcn') is None, item.get('lcn') or 0,
            sort_text(item.get('name', '')), item.get('channel', ''))


def apply_preferences(final, channels, epg_priority, prefs):
    """Assegna tvg-id/gruppo canonico, applica i filtri configurati e ordina per gruppo.

    Ritorna (canali tenuti, report degli esclusi con motivo)."""
    kept, excluded = [], []
    for item in final:
        entries = [e for key in item.get('members', [item['channel']]) for e in channels[key]]
        epg = pick_epg(entries, epg_priority)
        item['tvg_id'] = epg['tvg_id']
        raw_group = epg['group_title']
        item['group_title'] = canonical_group(raw_group, item.get('name', '')) \
            if prefs.get('normalize_groups') else raw_group
        reason = exclusion_reason(item, entries, prefs)
        if reason:
            excluded.append({'name': item.get('name', ''), 'channel': item.get('channel', ''),
                             'lcn': item.get('lcn'), 'scope': item.get('scope'),
                             'group_title': raw_group, 'reason': reason})
        else:
            kept.append(item)
    if prefs.get('sort_by_group'):
        kept.sort(key=group_sort_key)
    return kept, excluded


def set_streams(item, streams):
    item['streams'] = streams
    item['best'] = streams[0]
    item['backup1'] = streams[1] if len(streams) > 1 else None
    item['backup2'] = streams[2] if len(streams) > 2 else None
    item['fallback'] = [s for s in streams if (s.get('score') or 0) == 0]


def official_keys(entry):
    names = [entry['name']] + list(entry.get('aka', []))
    keys = []
    for n in names:
        k = name_key(n)
        if not k:
            continue
        keys.append(k)
        # i marchi Discovery sono pubblicati nelle playlist senza prefisso (es. "Discovery NOVE" -> NOVE)
        for prefix in ('WARNERBROSDISCOVERY', 'DISCOVERY'):
            if k.startswith(prefix) and len(k) - len(prefix) >= 2:
                keys.append(k[len(prefix):])
                break
        # varianti con/senza "TV" finale (es. "TELECOLOR" vs "TELECOLOR TV")
        keys.append(k + 'TV')
        if k.endswith('TV') and len(k) > 5:
            keys.append(k[:-2])
    return list(dict.fromkeys(keys))


def match_channel(entry, channel_keys, name_aliases):
    keys = official_keys(entry)
    for k in keys:
        if k in channel_keys:
            return k
    for k in keys:
        target = name_aliases.get(k)
        if target in channel_keys:
            return target
    return None


def assign_lcn(table_entries, channel_keys, name_aliases):
    """Abbina le voci ufficiali ai canali raccolti. Il nazionale ha precedenza assoluta sulla Sicilia."""
    national = [e for e in table_entries if e['scope'] == 'national']
    regional = [e for e in table_entries if e['scope'] != 'national']
    national_lcns = {e['lcn'] for e in national}

    assignments, unmatched, skipped = [], [], []
    national_channels = set()

    for e in national:
        key = match_channel(e, channel_keys, name_aliases)
        if key:
            national_channels.add(key)
            assignments.append((e, key))
        else:
            unmatched.append(e)

    for e in regional:
        key = match_channel(e, channel_keys, name_aliases)
        if not key:
            unmatched.append(e)
        elif e['lcn'] in national_lcns or key in national_channels:
            skipped.append({'entry': e, 'channel': key, 'reason': 'precedenza nazionale'})
        else:
            assignments.append((e, key))
    return assignments, unmatched, skipped


def build_playlists(channels, probes, table_entries, logo_priority, name_aliases):
    keys = set(channels)
    assignments, unmatched, skipped = assign_lcn(table_entries, keys, name_aliases)

    ranked = {k: rank_streams(probes.get(k) or channels[k]) for k in channels}
    items, official_without_stream = [], []
    numbered_channels = set()

    for e, key in assignments:
        streams = ranked[key]
        if not streams:
            official_without_stream.append({'lcn': e['lcn'], 'name': e['name'], 'channel': key})
            continue
        numbered_channels.add(key)
        items.append({'lcn': e['lcn'], 'scope': e['scope'], 'official_name': e['name'], 'channel': key})

    items.sort(key=lambda i: (i['lcn'], SCOPE_ORDER.get(i['scope'], 1), sort_text(i['channel'])))
    for key in sorted(keys - numbered_channels):
        if ranked[key]:
            items.append({'lcn': None, 'scope': None, 'official_name': None, 'channel': key})
    # i canali non numerati vanno in coda in ordine alfabetico del nome mostrato
    numbered = [i for i in items if i['lcn'] is not None]
    plain = [i for i in items if i['lcn'] is None]

    quarantined = []
    final = []
    for item in numbered + sorted(plain, key=lambda i: sort_text(channel_name(channels[i['channel']], logo_priority))):
        entries = channels[item['channel']]
        name = channel_name(entries, logo_priority)
        if not name or is_technical_id(name):
            quarantined.append({'channel': item['channel'], 'name': name})
            continue
        item['name'] = name
        item['tvg_logo'] = pick_logo(entries, logo_priority)
        set_streams(item, ranked[item['channel']])
        final.append(item)
    return final, {'unmatched': unmatched, 'skipped': skipped,
                   'official_without_stream': official_without_stream, 'quarantined': quarantined}


def esc(value):
    return str(value).replace('"', "'")


def render(final, epg_urls=()):
    header = '#EXTM3U'
    if epg_urls:
        joined = ','.join(epg_urls)
        header += f' x-tvg-url="{joined}" url-tvg="{joined}"'
    m3u = [header]
    m3u_full = [header]
    for item in final:
        chno = item['lcn'] if item['lcn'] is not None else ''
        head = (f'tvg-id="{esc(item.get("tvg_id", ""))}" tvg-chno="{chno}" tvg-name="{esc(item["name"])}" '
                f'tvg-logo="{item["tvg_logo"]}" group-title="{esc(item.get("group_title", ""))}"')
        m3u.append(f'#EXTINF:-1 {head},{item["name"]}')
        m3u.append(item['best']['url'])

        sources = [item['best'], item['backup1'], item['backup2'], *item['fallback']]
        seen = set()
        for src in sources:
            if not src or not src.get('url') or src['url'] in seen:
                continue
            seen.add(src['url'])
            m3u_full.append(f'#EXTINF:-1 {head},{item["name"]} [{src.get("playlist", "")}]')
            m3u_full.append(src['url'])
    return '\n'.join(m3u), '\n'.join(m3u_full)


def unmatched_report(unmatched, channel_keys):
    report = []
    for e in unmatched:
        key = name_key(e['name'])
        report.append({
            'lcn': e['lcn'], 'scope': e['scope'], 'name': e['name'], 'key': key,
            'closest_channels': difflib.get_close_matches(key, channel_keys, n=3, cutoff=0.8),
        })
    return report


def main():
    channels = json.loads(CHANNELS_FILE.read_text(encoding='utf-8'))
    probes = json.loads(PROBE_FILE.read_text(encoding='utf-8'))
    table = json.loads(LCN_FILE.read_text(encoding='utf-8'))
    sources = yaml.safe_load(SOURCES_FILE.read_text(encoding='utf-8'))['sources']
    logo_priority = {s['name']: s.get('logo_priority', 99) for s in sources}
    name_aliases = json.loads(NAME_ALIASES_FILE.read_text(encoding='utf-8')) if NAME_ALIASES_FILE.exists() else {}

    final, report = build_playlists(channels, probes, table['entries'], logo_priority, name_aliases)
    before = {'total': len(final), 'numbered': sum(1 for i in final if i['lcn'] is not None)}
    overrides = json.loads(DISPLAY_NAMES_FILE.read_text(encoding='utf-8')) if DISPLAY_NAMES_FILE.exists() else {}
    from cleanup import finalize
    merges = json.loads(MERGES_FILE.read_text(encoding='utf-8')) if MERGES_FILE.exists() else {}
    final, cleanup_report = finalize(final, channels, logo_priority, overrides, merges)
    # gruppi canonici, filtri radio/regionali e ordine per gruppo (config/playlist_preferences.yaml):
    # prima della Quality Selection, cosi' i canali esclusi non vengono misurati
    prefs = load_playlist_preferences()
    epg_priority = {s['name']: s.get('epg_priority', 99) for s in sources}
    final, excluded = apply_preferences(final, channels, epg_priority, prefs)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    EXCLUDED_FILE.write_text(json.dumps(
        {'total': len(excluded), 'by_reason': dict(Counter(e['reason'] for e in excluded)),
         'excluded': excluded}, indent=2, ensure_ascii=False), encoding='utf-8')
    if excluded:
        print(f"Preferenze playlist: esclusi {len(excluded)} canali "
              f"({dict(Counter(e['reason'] for e in excluded))}), restano {len(final)}")
    quality_report = None
    if os.environ.get('QUALITY_CHECK', '1') != '0':
        import quality
        quality_report = quality.apply_quality(final, set_streams, is_official)
        (OUTPUT_DIR / 'quality_report.json').write_text(
            json.dumps(quality_report, indent=2, ensure_ascii=False), encoding='utf-8')
        print(f"Quality check: {quality_report['summary']}")
    epg_urls = []
    if EPG_FILE.exists():
        epg_urls = json.loads(EPG_FILE.read_text(encoding='utf-8')).get('_all', [])
    if epg_urls and os.environ.get('EPG_CHECK', '1') != '0':
        import epg_check
        epg_urls, epg_report = epg_check.filter_reachable(epg_urls)
        (OUTPUT_DIR / 'epg_report.json').write_text(
            json.dumps(epg_report, indent=2, ensure_ascii=False), encoding='utf-8')
        print(f"EPG: {len(epg_urls)} raggiungibili, {len(epg_report['excluded'])} esclusi")
    m3u, m3u_full = render(final, epg_urls)

    numbered = [i for i in final if i['lcn'] is not None]
    SELECTED_FILE.write_text(json.dumps(
        {(f"{i['lcn']}:{i['channel']}" if i['lcn'] is not None else i['channel']):
         {k: v for k, v in i.items() if k != 'streams'} for i in final},
        indent=2, ensure_ascii=False), encoding='utf-8')
    DUPLICATE_STREAMS_FILE.write_text(json.dumps(
        cleanup_report['numbered_duplicates_removed'], indent=2, ensure_ascii=False), encoding='utf-8')
    DEDUP_REPORT_FILE.write_text(json.dumps({
        'before': before,
        'after': {'total': len(final), 'numbered': len(numbered)},
        'excluded_by_preferences': {'total': len(excluded),
                                    'by_reason': dict(Counter(e['reason'] for e in excluded))},
        'plain_removed_as_numbered': cleanup_report['plain_removed_as_numbered'],
        'plain_folded_into_numbered': cleanup_report['plain_folded_into_numbered'],
        'plain_merged': cleanup_report['plain_merged'],
        'names_normalized': cleanup_report['names_normalized'],
    }, indent=2, ensure_ascii=False), encoding='utf-8')
    PLAYLIST_FILE.write_text(m3u, encoding='utf-8')
    PLAYLIST_FULL_FILE.write_text(m3u_full, encoding='utf-8')
    QUARANTINE_FILE.write_text(json.dumps(report['quarantined'], indent=2, ensure_ascii=False), encoding='utf-8')
    UNMATCHED_FILE.write_text(json.dumps({
        'official_without_channel': unmatched_report(report['unmatched'], list(channels)),
        'official_without_stream': report['official_without_stream'],
        'skipped_regional': report['skipped'],
    }, indent=2, ensure_ascii=False), encoding='utf-8')
    LCN_REPORT_FILE.write_text(json.dumps({
        'lcn_source': 'official',
        'assigned': len(numbered),
        'national': sum(1 for i in numbered if i['scope'] == 'national'),
        'regional': sum(1 for i in numbered if i['scope'] != 'national'),
        'without_lcn': len(final) - len(numbered),
        'official_without_channel': len(report['unmatched']),
        'official_without_stream': len(report['official_without_stream']),
        'quarantined_technical': len(report['quarantined']),
    }, indent=2, ensure_ascii=False), encoding='utf-8')

    print('numbered channels:', len(numbered))
    print('without LCN:', len(final) - len(numbered))
    print('selector completed')


if __name__ == '__main__':
    main()
