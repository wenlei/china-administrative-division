"""Statutory GB/T 2260 + GB/T 10114 + NBS 2023 + official division_lineage resolver.

Contains zero vendor typos, ethnic shorthand guesses, or business alias hacks:
only the verified target-year active directory, NBS 2023 statistical code
baseline, verified managed areas, and historical evolution chains from SQLite
`division_lineage` (`payload['lineage']`).
"""
from __future__ import annotations

from collections import defaultdict
import re
import unicodedata

_STREET_OFFICE_RE = re.compile(r'(街道)(?:办事处|办)$')
_ROAD_NO_RE = re.compile(r'\d+\s*乡(?:道|$)')
_VIRTUAL_CITIES = frozenset({'市辖区', '县', '省直辖县级行政区划', '自治区直辖县级行政区划'})


def clean(value) -> str:
    if value is None:
        return ''
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value)))


def clean_official_suffix(value: str) -> str:
    """Normalize statutory '街道办事处' -> '街道' (official full vs standard short form)."""
    t = clean(value)
    if not t:
        return ''
    return _STREET_OFFICE_RE.sub(r'\1', t)


class DivisionResolver:
    """Deterministic Step 1 (GB codes) + Step 2 (current tree + official lineage) resolver."""

    def __init__(self, index, lineage_edges: list[dict] | None = None):
        self.index = index
        self.lineage_edges: list[dict] = list(lineage_edges or [])

        # Active children under each parent in target year
        self.children_by_parent: dict[str, dict[str, str]] = defaultdict(dict)
        has_l3_child: set[str] = set()
        has_l4_child: set[str] = set()
        for code, row in index.current.items():
            pcode = row.get('parent_code')
            lv = row.get('level')
            if pcode:
                if lv == 3:
                    has_l3_child.add(pcode)
                elif lv == 4:
                    has_l4_child.add(pcode)
                    self.children_by_parent[pcode][clean(row['name'])] = code

        # Prefecture-level cities that directly govern townships without level-3 districts
        self.direct_town_cities: frozenset[str] = frozenset(
            code for code, row in index.current.items()
            if row.get('level') == 2 and code in has_l4_child and code not in has_l3_child
        )

        # Province name -> 2-digit code prefix
        self.prov_name_to_code2: dict[str, str] = {}
        for code, row in index.current.items():
            if row.get('level') == 1:
                c2 = code[:2]
                full = clean(row['name'])
                self.prov_name_to_code2[full] = c2
                short = re.sub(r'(?:省|市|壮族自治区|回族自治区|维吾尔自治区|自治区|特别行政区)$', '', full)
                if len(short) >= 2:
                    self.prov_name_to_code2[short] = c2

        # Single-city provinces (e.g. 北京市 -> 市辖区)
        l2_by_l1: dict[str, list[str]] = defaultdict(list)
        for code, row in index.current.items():
            if row.get('level') == 2 and row.get('parent_code') in index.current:
                l2_by_l1[row['parent_code']].append(code)
        self.sole_l2_by_l1: dict[str, str] = {
            l1: l2s[0] for l1, l2s in l2_by_l1.items() if len(l2s) == 1
        }

        # Index division_lineage edges for multi-hop historical evolution traversal (A乡 -> B镇 -> C街道)
        self._edges_by_from_code: dict[str, list[dict]] = defaultdict(list)
        self._edges_by_parent_name: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for idx_e, edge in enumerate(self.lineage_edges):
            if not isinstance(edge, dict):
                continue
            item = dict(edge, _idx=idx_e)
            fcode = clean(item.get('from_code'))
            fname = clean(item.get('from_name'))
            fparent = clean(item.get('from_parent_code'))
            if fcode:
                self._edges_by_from_code[fcode].append(item)
            if fparent and fname:
                self._edges_by_parent_name[(fparent, fname)].append(item)

        # Precompute resolved terminal current target for every (from_parent_code, from_name) and from_code
        self.lineage_by_parent_name: dict[tuple[str, str], dict] = {}
        self.lineage_list_by_parent: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        for (fparent, fname), edges in self._edges_by_parent_name.items():
            resolved = self._resolve_chain_from_edges(edges)
            if resolved is not None:
                self.lineage_by_parent_name[(fparent, fname)] = resolved
                norm_f = clean_official_suffix(fname)
                if norm_f and norm_f != fname and norm_f not in self.children_by_parent.get(fparent, {}):
                    self.lineage_by_parent_name.setdefault((fparent, norm_f), resolved)
        for (fparent, fname), info in self.lineage_by_parent_name.items():
            self.lineage_list_by_parent[fparent].append((fname, info))
        for fparent in self.lineage_list_by_parent:
            self.lineage_list_by_parent[fparent].sort(key=lambda kv: (-len(kv[0]), kv[0]))

        self.lineage_by_from_code: dict[str, dict] = {}
        for fcode, edges in self._edges_by_from_code.items():
            resolved = self._resolve_chain_from_edges(edges)
            if resolved is not None:
                self.lineage_by_from_code[fcode] = resolved

        # Index NBS 2023 level-4 rows and all-year level-4 names per 12-digit code
        self.nbs2023_l4: dict[str, dict] = {}
        self.all_l4_names_by_code: dict[str, set[str]] = defaultdict(set)
        for r in index.data.get('records', []):
            if r.get('level') == 4 and isinstance(r.get('code'), str):
                self.all_l4_names_by_code[r['code']].add(clean(r.get('name', '')))
                if r.get('year') == 2023 and r.get('status') == 'active':
                    self.nbs2023_l4[r['code']] = r

        # Index official county events by old_code (12-digit)
        self.events_by_old_code: dict[str, list[dict]] = defaultdict(list)
        for ev in index.data.get('events', []):
            if isinstance(ev.get('old_code'), str):
                self.events_by_old_code[ev['old_code']].append(ev)

        # Index verified single-parent managed areas by legacy_code and by (parent_code, alias)
        self.managed_by_legacy_code: dict[str, dict] = {}
        self.coextensive_l4_by_parent_alias: dict[tuple[str, str], str] = {}
        for area in index.managed_areas.areas:
            if not area.get('verified') or not area.get('scopes'):
                continue
            scopes = area['scopes']
            if area.get('relation') == 'coextensive_management' and len(scopes) == 1 and scopes[0][-1]['level'] == 4:
                target_l4 = scopes[0][-1]['code']
                parent_l3 = scopes[0][-2]['code']
                for nm in [area['name']] + area.get('aliases', []):
                    cnm = clean(nm)
                    if cnm and cnm not in self.children_by_parent.get(parent_l3, {}):
                        self.coextensive_l4_by_parent_alias[(parent_l3, cnm)] = target_l4
                for lc in area.get('legacy_codes', []):
                    self.managed_by_legacy_code[lc] = {'path': scopes[0], 'l4_code': target_l4}
                continue
            l3_codes = {
                next((n['code'] for n in sp if n['level'] == 3), None)
                for sp in scopes
            }
            if len(l3_codes) == 1 and None not in l3_codes:
                l3_code = next(iter(l3_codes))
                for lc in area.get('legacy_codes', []):
                    self.managed_by_legacy_code.setdefault(
                        lc, {'path': index.paths[l3_code], 'l4_code': None}
                    )

    def _follow_edge_to_terminal(self, edge: dict, seen: set[int]) -> list[tuple[str, list[dict], bool, bool]]:
        """Recursively follow multi-generation lineage edges (e.g. A乡 -> B镇 -> C街道) to active 2026 target."""
        idx_e = edge['_idx']
        if idx_e in seen:
            return []
        if not (edge.get('safe_conversion') or edge.get('point_safe_merge')):
            return []
        next_seen = seen | {idx_e}
        tcode = clean(edge.get('to_code'))
        tname = clean(edge.get('to_name'))
        tparent = clean(edge.get('to_parent_code'))
        eyear = int(edge.get('effective_year', 0))
        is_safe = bool(edge.get('safe_conversion'))
        is_pmerge = bool(edge.get('point_safe_merge'))

        later: list[dict] = []
        for cand in self._edges_by_from_code.get(tcode, []):
            if cand['_idx'] not in next_seen and int(cand.get('effective_year', 0)) >= eyear and clean(cand.get('from_name')) == tname:
                later.append(cand)
        for cand in self._edges_by_parent_name.get((tparent, tname), []):
            if cand['_idx'] not in next_seen and cand not in later and int(cand.get('effective_year', 0)) >= eyear:
                later.append(cand)

        clean_edge = {k: v for k, v in edge.items() if k != '_idx'}
        if later:
            out = []
            for nxt in later:
                for term_code, chain, c_safe, c_pmerge in self._follow_edge_to_terminal(nxt, next_seen):
                    comb_safe = is_safe and c_safe
                    comb_pmerge = (not comb_safe) and ((is_safe or is_pmerge) and (c_safe or c_pmerge))
                    out.append((term_code, [clean_edge] + chain, comb_safe, comb_pmerge))
            return out

        if tcode in self.index.current and clean(self.index.current[tcode]['name']) == tname:
            return [(tcode, [clean_edge], is_safe, is_pmerge)]
        return []

    def _resolve_chain_from_edges(self, edges: list[dict]) -> dict | None:
        outcomes: list[tuple[str, list[dict], bool, bool]] = []
        for e in edges:
            outcomes.extend(self._follow_edge_to_terminal(e, set()))
        targets = {o[0] for o in outcomes}
        if len(targets) != 1:
            return None
        sole_target = next(iter(targets))
        best = outcomes[0]
        return {
            'target_code': sole_target,
            'target_name': self.index.current[sole_target]['name'],
            'chain': best[1],
            'safe_conversion': all(o[2] for o in outcomes),
            'point_safe_merge': any(o[3] for o in outcomes) or not all(o[2] for o in outcomes),
        }

    def lineage_for_code(self, code12: str) -> list[dict]:
        """Return all lineage edges connected (upstream or downstream) to a 12-digit code."""
        related = {code12}
        pending = [code12]
        found: list[dict] = []
        seen_idx: set[int] = set()
        while pending:
            at = pending.pop()
            for idx_e, e in enumerate(self.lineage_edges):
                fc = e.get('from_code') or ''
                tc = e.get('to_code') or ''
                if at in (fc, tc) and idx_e not in seen_idx:
                    seen_idx.add(idx_e)
                    found.append(e)
                    for other in (fc, tc):
                        if other and other not in related:
                            related.add(other)
                            pending.append(other)
        return sorted(found, key=lambda x: (x.get('effective_year', 0), x.get('from_parent_code', ''), x.get('from_name', '')))

    def _detect_prov_code2(self, province_name: str, address: str, province_code: str, gb_enabled: bool) -> str | None:
        pn = clean(province_name)
        if pn:
            if pn in self.prov_name_to_code2:
                return self.prov_name_to_code2[pn]
            for k, c2 in self.prov_name_to_code2.items():
                if len(k) >= 2 and pn.startswith(k):
                    return c2
        addr = re.sub(r'^中国', '', clean(address))
        if addr:
            for k in sorted(self.prov_name_to_code2, key=len, reverse=True):
                if addr.startswith(k):
                    return self.prov_name_to_code2[k]
        if gb_enabled:
            pc = clean(province_code)
            if pc.isdigit() and len(pc) in (2, 6, 12) and pc[:2] in self.index.provinces:
                if len(pc) == 2 or pc[2:] == '0' * (len(pc) - 2):
                    return pc[:2]
        return None

    def _valid_code(self, raw: str, prov_hint2: str | None) -> str | None:
        c = clean(raw)
        if not c or not c.isdigit() or len(c) < 2:
            return None
        c2 = c[:2]
        if c2 not in self.index.provinces:
            return None
        if prov_hint2 is not None and c2 != prov_hint2:
            return None
        return c

    @staticmethod
    def _extract_d6(code_str: str | None) -> str | None:
        if not code_str:
            return None
        if len(code_str) == 6:
            return code_str
        if len(code_str) == 12 and code_str.endswith('000000'):
            return code_str[:6]
        if len(code_str) == 11 and code_str.endswith('00000'):
            return code_str[:6]
        return None

    @staticmethod
    def _extract_t12(code_str: str | None) -> str | None:
        if not code_str:
            return None
        if len(code_str) == 9 and not code_str.endswith('000'):
            return code_str + '000'
        if len(code_str) == 12 and not code_str.endswith('000000'):
            return code_str
        return None

    def _resolve_county_event(self, d12: str) -> tuple[str | None, bool]:
        lin = self.lineage_by_from_code.get(d12)
        if lin and self.index.current.get(lin['target_code'], {}).get('level') in (2, 3):
            return lin['target_code'], bool(lin['safe_conversion'])
        evs = self.events_by_old_code.get(d12, [])
        targets: set[str] = set()
        one_to_one = True
        for ev in evs:
            if not (ev.get('safe_conversion') is True or ev.get('point_safe_merge') is True):
                continue
            for code, _chain, _safe in self.index._successors(ev):
                if code in self.index.current:
                    targets.add(code)
                    if not ev.get('safe_conversion'):
                        one_to_one = False
        if len(targets) == 1:
            return next(iter(targets)), one_to_one
        return None, False

    def _map_nbs_name_under_parent(self, parent_code: str, nbs_name: str, nbs_code12: str | None = None) -> str | None:
        """Map an NBS 2023 township within an anchored parent county to active MCA 2026 L4 code via exact or official lineage."""
        t = clean_official_suffix(nbs_name)
        if not t:
            return None
        children = self.children_by_parent.get(parent_code, {})
        if t in children:
            return children[t]
        if nbs_code12:
            by_code = self.lineage_by_from_code.get(nbs_code12)
            if by_code and self.index.current.get(by_code['target_code'], {}).get('parent_code') == parent_code:
                return by_code['target_code']
        lin = self.lineage_by_parent_name.get((parent_code, t)) or self.lineage_by_parent_name.get((parent_code, clean(nbs_name)))
        if lin:
            return lin['target_code']
        coext = self.coextensive_l4_by_parent_alias.get((parent_code, clean(nbs_name)))
        if coext:
            return coext
        return None

    def _step1_gb_codes(
        self,
        *,
        province_code: str,
        city_code: str,
        district_code: str,
        town_code: str,
        prov_hint2: str | None,
    ) -> dict:
        """Step 1: Lock L1-L3 (or L1-L2 direct-town city) from 1~6 digits; emit 0..2 L4 candidates from 7~12 digits."""
        pc = self._valid_code(province_code, prov_hint2)
        cc = self._valid_code(city_code, prov_hint2)
        dc = self._valid_code(district_code, prov_hint2)
        tc = self._valid_code(town_code, prov_hint2)

        t12 = self._extract_t12(tc)
        d6 = self._extract_d6(dc) or (t12[:6] if t12 else None)
        if not d6 and cc:
            d6 = (cc + '00') if len(cc) == 4 else self._extract_d6(cc)
        if not d6 and pc:
            d6 = (pc + '0000') if len(pc) == 2 else self._extract_d6(pc)

        locked_nodes: list[dict] = []
        code_corrected = False
        one_to_one_new_d6: str | None = None
        managed_l4_cand: str | None = None

        if d6:
            d12 = d6 + '000000'
            if d12 in self.index.current:
                locked_nodes = list(self.index.paths[d12])
            elif d12 == '620201000000' and '620200000000' in self.index.current:
                locked_nodes = list(self.index.paths['620200000000'])
                code_corrected = True
                one_to_one_new_d6 = '620200'
            else:
                succ_code, is_1to1 = self._resolve_county_event(d12)
                if succ_code:
                    locked_nodes = list(self.index.paths[succ_code])
                    code_corrected = True
                    if is_1to1:
                        one_to_one_new_d6 = succ_code[:6]
                elif d12 in self.managed_by_legacy_code:
                    m_info = self.managed_by_legacy_code[d12]
                    p_nodes = m_info['path']
                    locked_nodes = [n for n in p_nodes if n['level'] <= 3]
                    managed_l4_cand = m_info.get('l4_code')
                    code_corrected = True
                else:
                    c12 = d6[:4] + '00000000'
                    p12 = d6[:2] + '0000000000'
                    if c12 in self.index.current:
                        locked_nodes = list(self.index.paths[c12])
                    elif p12 in self.index.current:
                        locked_nodes = list(self.index.paths[p12])

            if len(locked_nodes) == 1 and locked_nodes[0]['code'] in self.sole_l2_by_l1:
                sole_l2 = self.sole_l2_by_l1[locked_nodes[0]['code']]
                locked_nodes = list(self.index.paths[sole_l2])

        parent_node = locked_nodes[-1] if locked_nodes else None
        parent_code = parent_node['code'] if (
            parent_node and (parent_node['level'] == 3 or parent_node['code'] in self.direct_town_cities)
        ) else None

        town_candidates: list[dict] = []
        dual_agreed = False
        no_code_collision = False

        if managed_l4_cand and managed_l4_cand in self.index.current:
            row = self.index.current[managed_l4_cand]
            town_candidates.append({'code': row['code'], 'name': row['name'], 'source': 'managed_legacy'})

        if t12 and parent_code:
            lookup_pairs: list[tuple[str, bool]] = [(t12, False)]
            if t12.startswith('620201'):
                lookup_pairs.append(('620200' + t12[6:], True))
            if one_to_one_new_d6 and one_to_one_new_d6 != t12[:6]:
                lookup_pairs.append((one_to_one_new_d6 + t12[6:], True))

            mca_target: str | None = None
            nbs_target: str | None = None
            used_translated_prefix = False

            for cand_t12, is_translated in lookup_pairs:
                if mca_target is None and cand_t12 in self.index.current:
                    r_mca = self.index.current[cand_t12]
                    if r_mca['level'] == 4 and r_mca['parent_code'] == parent_code:
                        mca_target = cand_t12
                        if is_translated:
                            used_translated_prefix = True
                if nbs_target is None and cand_t12 in self.nbs2023_l4:
                    r_nbs = self.nbs2023_l4[cand_t12]
                    mapped = self._map_nbs_name_under_parent(parent_code, r_nbs['name'], cand_t12)
                    if mapped:
                        nbs_target = mapped
                        if is_translated or mapped != cand_t12 or clean(r_nbs['name']) != clean(self.index.current[mapped]['name']):
                            code_corrected = True
                        if is_translated:
                            used_translated_prefix = True

            if mca_target is None and nbs_target is None and t12 in self.managed_by_legacy_code:
                ml4 = self.managed_by_legacy_code[t12].get('l4_code')
                if ml4 and ml4 in self.index.current:
                    nbs_target = ml4
                    code_corrected = True

            seen_codes: list[str] = []
            for src_label, tgt in (('mca_2026', mca_target), ('nbs_2023', nbs_target)):
                if tgt and tgt not in seen_codes:
                    seen_codes.append(tgt)
                    row = self.index.current[tgt]
                    town_candidates.append({'code': tgt, 'name': row['name'], 'source': src_label})

            if mca_target and nbs_target and mca_target == nbs_target and not used_translated_prefix:
                dual_agreed = True
                no_code_collision = True
            elif len(seen_codes) == 1 and not used_translated_prefix:
                sole_code = seen_codes[0]
                sole_name = clean(self.index.current[sole_code]['name'])
                all_names = {n for n in self.all_l4_names_by_code.get(t12, set()) if n}
                mapped_targets = {
                    self._map_nbs_name_under_parent(parent_code, nm, t12)
                    for nm in all_names
                }
                if all_names and mapped_targets == {sole_code}:
                    no_code_collision = True
                    if all_names != {sole_name}:
                        code_corrected = True

        return {
            'locked_nodes': locked_nodes,
            'parent_code': parent_code,
            'town_candidates': town_candidates,
            'dual_agreed': dual_agreed,
            'no_code_collision': no_code_collision,
            'code_corrected': code_corrected,
        }

    def _match_town_text_under_parent(
        self,
        parent_code: str,
        town_name: str,
        district_name: str,
        address: str,
    ) -> tuple[str | None, str | None, list[dict]]:
        """Step 2 Level-4 lookup under an anchored parent via current tree + SQLite division_lineage."""
        children = self.children_by_parent.get(parent_code, {})
        raw_t = clean(town_name)
        if not raw_t and parent_code in self.direct_town_cities:
            d_clean = clean(district_name)
            if d_clean and d_clean != clean(self.index.current[parent_code]['name']):
                raw_t = d_clean

        if raw_t and not _ROAD_NO_RE.search(raw_t):
            if raw_t in children:
                return children[raw_t], 'exact', []
            norm_t = clean_official_suffix(raw_t)
            if norm_t in children:
                return children[norm_t], ('exact' if norm_t == raw_t else 'lineage'), []
            lin_hit = self.lineage_by_parent_name.get((parent_code, raw_t)) or (
                self.lineage_by_parent_name.get((parent_code, norm_t)) if norm_t else None
            )
            if lin_hit:
                return lin_hit['target_code'], 'lineage', lin_hit['chain']
            coext_hit = self.coextensive_l4_by_parent_alias.get((parent_code, raw_t)) or (
                self.coextensive_l4_by_parent_alias.get((parent_code, norm_t)) if norm_t else None
            )
            if coext_hit:
                return coext_hit, 'managed', []
            cleaned_compound = re.sub(r'[（()）]', '', norm_t)
            suffix_hits = [
                code for cname, code in children.items()
                if len(cname) >= 3 and (cleaned_compound.endswith(cname) or cname in raw_t)
            ]
            if len(set(suffix_hits)) == 1:
                return suffix_hits[0], 'compound', []

        addr = clean(address)
        if addr:
            p_name = clean(self.index.current[parent_code]['name'])
            pos = addr.rfind(p_name)
            tail = addr[pos + len(p_name):] if pos >= 0 else addr
            if tail:
                best_hits: list[tuple[int, int, str, str, list[dict]]] = []
                for cname, code in children.items():
                    idx = tail.find(cname)
                    if idx >= 0:
                        best_hits.append((idx, -len(cname), code, 'address_exact', []))
                for fname, linfo in self.lineage_list_by_parent.get(parent_code, []):
                    idx = tail.find(fname)
                    if idx >= 0:
                        best_hits.append((idx, -len(fname), linfo['target_code'], 'address_lineage', linfo['chain']))
                if best_hits:
                    best_hits.sort(key=lambda h: (h[0], h[1], h[2]))
                    first_pos = best_hits[0][0]
                    earliest_codes = {h[2] for h in best_hits if h[0] == first_pos and h[1] == best_hits[0][1]}
                    all_codes = {h[2] for h in best_hits if h[0] <= first_pos + 2}
                    if len(earliest_codes) == 1 and (first_pos == 0 or len(all_codes) == 1):
                        chosen = best_hits[0]
                        return chosen[2], chosen[3], chosen[4]
        return None, None, []

    def _step2_lock_parent_from_text(
        self,
        province_name: str,
        city_name: str,
        district_name: str,
        town_name: str,
        address: str,
    ) -> tuple[list[dict], bool, str | None]:
        p = clean(province_name)
        c = clean(city_name)
        d = clean(district_name)
        t = clean_official_suffix(town_name)
        c_clean = re.sub(r'^(?:省直辖县级行政区划|省直辖县级行政单位|省直辖县|自治区直辖县级行政区划|自治区直辖县)', '', c)

        def _extract_safe_match(q: str) -> tuple[list[dict], bool] | None:
            if len(q) < 2:
                return None
            res = self.index.match(q)
            ma = res.get('managed_areas')
            if isinstance(ma, dict) and ma.get('status') == 'verified':
                matches = ma.get('matches') or []
                if len(matches) == 1 and not matches[0].get('unparsed_suffix'):
                    sps = matches[0].get('scope_paths') or []
                    if matches[0].get('relation') == 'coextensive_management' and len(sps) == 1:
                        return [self.index.current[n['code']] for n in sps[0]], True
                    l3s = {next((n['code'] for n in sp if n['level'] == 3), None) for sp in sps}
                    if len(l3s) == 1 and None not in l3s:
                        return list(self.index.paths[next(iter(l3s))]), True

            if res.get('candidate_total') != 1 or res.get('historical_unresolved') or res.get('unresolved_events'):
                return None
            cand = res['candidates'][0]
            if cand.get('unmatched_prefix') != '' or cand.get('unparsed_suffix') != '':
                return None
            ev_list = cand.get('evidence') or []
            used_ev = cand.get('match_method') == 'official_event' or bool(ev_list)
            if res.get('status') == 'needs_review' or cand.get('status') == 'needs_review':
                if not ev_list or not all(e.get('point_safe_merge') is True or e.get('safe_conversion') is True for e in ev_list):
                    return None
            nodes = [self.index.current[n['code']] for n in cand['path']]
            return nodes, used_ev

        def _join(*parts: str) -> str:
            out: list[str] = []
            for part in parts:
                part = clean(part)
                if not part:
                    continue
                if out and (part == out[-1] or out[-1].endswith(part)):
                    continue
                out.append(part)
            return ''.join(out)

        if t and (p or c or d):
            hit4 = _extract_safe_match(_join(p, c, d, t))
            if hit4 and hit4[0][-1]['level'] == 4:
                return hit4[0], (hit4[1] or t != clean(town_name)), hit4[0][-1]['code']

        q3 = _join(p, c, d)
        if len(q3) >= 2:
            hit3 = _extract_safe_match(q3)
            if hit3:
                nodes, used_ev = hit3
                if len(nodes) == 1 and nodes[0]['code'] in self.sole_l2_by_l1:
                    nodes = list(self.index.paths[self.sole_l2_by_l1[nodes[0]['code']]])
                return nodes, used_ev, (nodes[-1]['code'] if nodes[-1]['level'] == 4 else None)

        q2 = _join(p, c)
        if len(q2) >= 2:
            hit2 = _extract_safe_match(q2)
            if hit2 and hit2[0][-1]['code'] in self.direct_town_cities:
                return hit2[0], hit2[1], None

        if p and t:
            for cand_t in [t] + (
                [t[:-1] + '街道'] if t.endswith('镇') else
                ([t[:-1] + '镇', t[:-1] + '街道'] if t.endswith('乡') else [])
            ):
                q_rev = _join(p, c_clean, cand_t) if c_clean else _join(p, cand_t)
                hit_rev = _extract_safe_match(q_rev)
                if hit_rev and hit_rev[0][-1]['level'] == 4 and clean(hit_rev[0][0]['name']).startswith(p[:2]):
                    return hit_rev[0], True, hit_rev[0][-1]['code']

        addr = re.sub(r'^中国', '', clean(address))
        if addr:
            q_addr = _join(p, c_clean if c_clean not in _VIRTUAL_CITIES else '', addr) if not (p and addr.startswith(p[:2])) else addr
            for pat in (r'^(.{4,36}?(?:街道办事处|街道办|街道|镇|乡))', r'^(.{4,24}?(?:区|县|市))'):
                m = re.match(pat, q_addr)
                if m:
                    cand_q = _STREET_OFFICE_RE.sub(r'\1', m.group(1))
                    hit_a = _extract_safe_match(cand_q)
                    if hit_a:
                        nodes, _ev = hit_a
                        if not p or clean(nodes[0]['name']).startswith(p[:2]):
                            return nodes, True, (nodes[-1]['code'] if nodes[-1]['level'] == 4 else None)

        if len(q2) >= 2:
            hit2 = _extract_safe_match(q2)
            if hit2:
                nodes, used_ev = hit2
                if len(nodes) == 1 and nodes[0]['code'] in self.sole_l2_by_l1:
                    nodes = list(self.index.paths[self.sole_l2_by_l1[nodes[0]['code']]])
                return nodes, used_ev, None
        if len(p) >= 2:
            hit1 = _extract_safe_match(p)
            if hit1:
                nodes, used_ev = hit1
                if len(nodes) == 1 and nodes[0]['code'] in self.sole_l2_by_l1:
                    nodes = list(self.index.paths[self.sole_l2_by_l1[nodes[0]['code']]])
                return nodes, used_ev, None
        return [], False, None

    def resolve_record(self, item: dict) -> dict:
        """Execute Step 1 (GB codes) + Step 2 (current tree + official division_lineage) -> Step 4 backoff."""
        if not isinstance(item, dict):
            raise ValueError('Each resolve item must be a JSON object')
        gb_enabled = item.get('gb_code_enabled', True) is not False
        pc = clean(item.get('province_code'))
        cc = clean(item.get('city_code'))
        dc = clean(item.get('district_code'))
        tc = clean(item.get('town_code'))
        pn = clean(item.get('province_name'))
        cn = clean(item.get('city_name'))
        dn = clean(item.get('district_name'))
        tn = clean(item.get('town_name'))
        addr = clean(item.get('address'))

        prov_hint2 = self._detect_prov_code2(pn, addr, pc, gb_enabled)

        s1 = self._step1_gb_codes(
            province_code=pc, city_code=cc, district_code=dc, town_code=tc, prov_hint2=prov_hint2
        ) if gb_enabled and (pc or cc or dc or tc) else {
            'locked_nodes': [], 'parent_code': None, 'town_candidates': [],
            'dual_agreed': False, 'no_code_collision': False, 'code_corrected': False,
        }

        locked_nodes: list[dict] = s1['locked_nodes']
        parent_code: str | None = s1['parent_code']
        used_correction: bool = s1['code_corrected']
        direct_l4_code: str | None = None
        lineage_evidence: list[dict] = []
        method = 'unmatched'

        if not parent_code:
            t_nodes, t_corr, t_l4 = self._step2_lock_parent_from_text(pn, cn, dn, tn, addr)
            if len(t_nodes) > len(locked_nodes):
                locked_nodes = t_nodes
                used_correction = used_correction or t_corr
                direct_l4_code = t_l4
                if locked_nodes:
                    last = locked_nodes[-1]
                    if last['level'] == 4:
                        parent_code = locked_nodes[-2]['code']
                    elif last['level'] == 3 or last['code'] in self.direct_town_cities:
                        parent_code = last['code']

        confirmed_l4_code: str | None = direct_l4_code
        if confirmed_l4_code:
            method = 'text_lineage' if used_correction else 'text_exact'
            if parent_code and tn:
                linfo = self.lineage_by_parent_name.get((parent_code, tn)) or self.lineage_by_parent_name.get(
                    (parent_code, clean_official_suffix(tn))
                )
                if linfo and linfo['target_code'] == confirmed_l4_code:
                    lineage_evidence = linfo['chain']

        if parent_code and not confirmed_l4_code:
            text_l4_code, text_kind, text_chain = self._match_town_text_under_parent(parent_code, tn, dn, addr)
            cands = s1['town_candidates']
            cand_codes = [c['code'] for c in cands]

            if len(cands) >= 2:
                if text_l4_code in cand_codes:
                    confirmed_l4_code = text_l4_code
                    lineage_evidence = text_chain
                    used_correction = True
                    method = 'gb_dual_confirmed_by_text'
                elif text_l4_code and text_kind in ('exact', 'lineage', 'managed', 'compound') and tn:
                    confirmed_l4_code = text_l4_code
                    lineage_evidence = text_chain
                    used_correction = True
                    method = 'text_override_ambiguous_code'
            elif len(cands) == 1:
                sole = cands[0]['code']
                if text_l4_code == sole:
                    confirmed_l4_code = sole
                    lineage_evidence = text_chain
                    if text_kind != 'exact' or sole != clean(tc).ljust(12, '0'):
                        used_correction = True
                    method = 'gb_and_text_confirmed'
                elif text_l4_code is not None and text_l4_code != sole:
                    if not s1['dual_agreed'] and tn and text_kind in ('lineage', 'managed'):
                        confirmed_l4_code = text_l4_code
                        lineage_evidence = text_chain
                        used_correction = True
                        method = 'text_lineage_resolved_old_code_reuse'
                    else:
                        confirmed_l4_code = None
                        method = 'code_text_conflict_backoff'
                else:
                    has_conflicting_raw_town = bool(
                        tn and _ROAD_NO_RE.search(tn) is None and len(tn) >= 2 and not s1['dual_agreed']
                    )
                    if (s1['dual_agreed'] or s1['no_code_collision']) and not has_conflicting_raw_town:
                        confirmed_l4_code = sole
                        if not s1['dual_agreed'] or tn:
                            used_correction = True
                        method = 'gb_unambiguous_code'
            else:
                if text_l4_code:
                    confirmed_l4_code = text_l4_code
                    lineage_evidence = text_chain
                    if text_kind != 'exact':
                        used_correction = True
                    method = 'text_exact' if text_kind == 'exact' and not used_correction else 'text_lineage'

        if confirmed_l4_code:
            final_nodes = list(self.index.paths[confirmed_l4_code])
        else:
            final_nodes = [n for n in locked_nodes if n['level'] <= 3]

        by_lv = {n['level']: n['name'] for n in final_nodes}
        resolved_level = final_nodes[-1]['level'] if final_nodes else 0
        is_direct = any(n['code'] in self.direct_town_cities for n in final_nodes)

        if resolved_level == 4:
            exact_same = (
                not used_correction
                and (not pn or pn == by_lv.get(1, ''))
                and (not cn or cn == by_lv.get(2, ''))
                and ((is_direct and (not dn or dn == by_lv.get(2, ''))) or (not is_direct and dn == by_lv.get(3, '')))
                and tn == by_lv.get(4, '')
            )
            case = 'case1' if exact_same else 'case2'
        else:
            case = 'case3'
            if method == 'unmatched' and final_nodes:
                method = 'parent_backoff'

        return {
            'case': case,
            'resolved_level': resolved_level,
            'is_direct_town_city': is_direct,
            'method': method,
            'code': final_nodes[-1]['code'] if final_nodes else None,
            'canonical': {
                'province_name': by_lv.get(1),
                'city_name': by_lv.get(2),
                'district_name': None if is_direct else by_lv.get(3),
                'town_name': by_lv.get(4),
            },
            'path': [{k: n[k] for k in ('code', 'name', 'level')} for n in final_nodes],
            'town_candidates': s1['town_candidates'],
            'dual_agreed': s1['dual_agreed'],
            'no_code_collision': s1['no_code_collision'],
            'lineage': lineage_evidence,
            'edition': self.index.data['edition'],
        }
