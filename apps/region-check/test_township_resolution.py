"""Tests for SQLite division_lineage hydration, multi-hop township evolution, and Step 1+2 resolution."""
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest

from lineage_db import export_lineage_from_sqlite, populate_sqlite_lineage
from region_check import RegionIndex
from server import BoundedServer
from test_region_check import write_data


def make_resolution_fixture(directory):
    records = []

    def row(code, name, level, parent=None, year=2026, status='active'):
        records.append({
            'code': code.ljust(12, '0'),
            'name': name,
            'level': level,
            'parent_code': parent.ljust(12, '0') if parent else None,
            'year': year,
            'status': status,
        })

    for c2, pname in [
        ('32', '江苏省'), ('34', '安徽省'), ('41', '河南省'),
        ('44', '广东省'), ('45', '广西壮族自治区'), ('62', '甘肃省'), ('65', '新疆维吾尔自治区'),
    ]:
        row(c2 + '0000', pname, 1)

    # Normal prefecture + county with MCA vs NBS swapped township codes (许昌市禹州市: 111/112 swapped)
    row('411000', '许昌市', 2, '410000')
    row('411081', '禹州市', 3, '411000')
    row('411081111', '郭连镇', 4, '411081', year=2026)
    row('411081112', '范坡镇', 4, '411081', year=2026)
    row('411081119', '小吕镇', 4, '411081', year=2026)
    row('411081111', '范坡镇', 4, '411081', year=2023)
    row('411081112', '郭连镇', 4, '411081', year=2023)

    # 洛阳市洛龙区 (multi-hop lineage: 李楼乡 -> 李楼镇 -> 李楼街道 + old code reuse 410311107)
    row('410300', '洛阳市', 2, '410000')
    row('410305', '涧西区', 3, '410300')
    row('410311', '洛龙区', 3, '410300')
    row('410311010', '辛店街道', 4, '410311', year=2026)
    row('410311012', '李楼街道', 4, '410311', year=2026)
    row('410311107', '寇店镇', 4, '410311', year=2026)
    row('410311012', '李楼街道', 4, '410311', year=2023)
    row('410311194', '寇店镇', 4, '410311', year=2023)

    # 淮安市淮安区 (N:1 whole-township merger: 三堡乡 + 南闸镇 -> 漕运镇)
    row('320800', '淮安市', 2, '320000')
    row('320803', '淮安区', 3, '320800')
    row('320803121', '漕运镇', 4, '320803', year=2026)

    # 来宾市兴宾区凤凰镇 (MCA == NBS agreed code 451302101)
    row('451300', '来宾市', 2, '450000')
    row('451302', '兴宾区', 3, '451300')
    row('451302101', '凤凰镇', 4, '451302', year=2026)
    row('451302101', '凤凰镇', 4, '451302', year=2023)
    row('451302102', '良江镇', 4, '451302', year=2026)
    row('451302102', '良江镇', 4, '451302', year=2023)

    # 芜湖市无为市 (old county code 340225 -> 340281 + Sungrow 11-digit truncated code)
    row('340200', '芜湖市', 2, '340000')
    row('340281', '无为市', 3, '340200')
    row('340281100', '无城镇', 4, '340281', year=2026)

    # Direct-town prefecture cities: 中山市 (442000) & 嘉峪关市 (620200 + NBS virtual 620201)
    row('442000', '中山市', 2, '440000')
    row('442000103', '东凤镇', 4, '442000', year=2026)
    row('442000103', '东凤镇', 4, '442000', year=2023)

    row('620200', '嘉峪关市', 2, '620000')
    row('620200001', '雄关街道', 4, '620200', year=2026)
    row('620201', '嘉峪关市', 3, '620200', year=2023)
    row('620201001', '雄关街道', 4, '620201', year=2023)

    row('654000', '伊犁哈萨克自治州', 2, '650000')

    events = [{
        'year': 2019,
        'old_code': '340225000000',
        'old_name': '无为县',
        'old_name_candidates': ['无为县'],
        'successors': [{'code': '340281000000', 'name': '无为市', 'level': 3, 'parent_code': '340200000000'}],
        'reason': '撤销无为县，设立县级无为市',
        'source_url': 'https://example.gov.cn/wuwei',
        'safe_conversion': True,
        'point_safe_merge': False,
        'effective_date': None,
    }]

    # Hydrate division_lineage inside a real SQLite database (including 2-hop evolution 李楼乡 -> 李楼镇 -> 李楼街道)
    conn = sqlite3.connect(':memory:')
    populate_sqlite_lineage(conn, records=records, county_events=events, target_year=2026, include_townships=False)
    conn.executemany(
        """INSERT INTO division_lineage (
            effective_year, effective_date, level, change_type,
            from_code, from_name, from_parent_code,
            to_code, to_name, to_parent_code,
            approval_doc, source_url, safe_conversion, point_safe_merge
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (2016, None, 4, 'upgrade', '411081209000', '小吕乡', '411081000000',
             '411081119000', '小吕镇', '411081000000', '禹州市小吕乡撤乡设小吕镇', 'https://mzt.henan.gov.cn', 1, 0),
            (2011, None, 4, 'upgrade', '410311202000', '李楼乡', '410311000000',
             '410311107000', '李楼镇', '410311000000', '洛龙区李楼乡撤乡设李楼镇', 'https://mzt.henan.gov.cn', 1, 0),
            (2021, None, 4, 'upgrade', '410311107000', '李楼镇', '410311000000',
             '410311012000', '李楼街道', '410311000000', '洛龙区李楼镇撤镇设李楼街道', 'https://mzt.henan.gov.cn', 1, 0),
            (2018, None, 4, 'merge_whole', '320803204000', '三堡乡', '320803000000',
             '320803121000', '漕运镇', '320803000000', '苏政复〔2018〕48号撤销三堡乡等合并设立漕运镇', 'https://mzt.jiangsu.gov.cn', 0, 1),
            (2018, None, 4, 'merge_whole', '320803115000', '南闸镇', '320803000000',
             '320803121000', '漕运镇', '320803000000', '苏政复〔2018〕48号撤销南闸镇等合并设立漕运镇', 'https://mzt.jiangsu.gov.cn', 0, 1),
        ],
    )
    lineage = export_lineage_from_sqlite(conn)
    conn.close()

    payload = {
        'edition': '2026-12',
        'target_year': 2026,
        'snapshot_years': [2023, 2026],
        'provinces': [{'province': p, 'name': n, 'as_of': None} for p, n in [
            ('32', '江苏省'), ('34', '安徽省'), ('41', '河南省'), ('44', '广东省'),
            ('45', '广西壮族自治区'), ('62', '甘肃省'), ('65', '新疆维吾尔自治区'),
        ]],
        'records': records,
        'events': events,
        'lineage': lineage,
        'limitations': ['Test fixture'],
    }
    write_data(directory, payload)


class TownshipResolutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        make_resolution_fixture(cls.temp.name)
        cls.index = RegionIndex(cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_swapped_9_and_12_digit_code_disambiguates_via_step2_text_and_emits_candidates(self):
        r_nbs = self.index.resolve_record({
            'district_code': '411081',
            'town_code': '411081112000',
            'province_name': '河南省',
            'city_name': '许昌市',
            'district_name': '禹州市',
            'town_name': '郭连镇',
        })
        self.assertEqual(r_nbs['case'], 'case2')
        self.assertEqual(r_nbs['resolved_level'], 4)
        self.assertEqual(r_nbs['canonical']['town_name'], '郭连镇')
        self.assertEqual(r_nbs['code'], '411081111000')
        self.assertEqual({c['name'] for c in r_nbs['town_candidates']}, {'范坡镇', '郭连镇'})

        r_mca = self.index.resolve_record({
            'district_code': '411081',
            'town_code': '411081112',
            'province_name': '河南省',
            'city_name': '许昌市',
            'district_name': '禹州市',
            'town_name': '范坡镇',
        })
        self.assertEqual(r_mca['resolved_level'], 4)
        self.assertEqual(r_mca['canonical']['town_name'], '范坡镇')
        self.assertEqual(r_mca['code'], '411081112000')

        # Swapped code with NO text at all -> never guesses, backs off to Level 3 county and exposes 2 candidates!
        r_amb = self.index.resolve_record({
            'district_code': '411081',
            'town_code': '411081112',
            'province_name': '河南省',
        })
        self.assertEqual(r_amb['case'], 'case3')
        self.assertEqual(r_amb['resolved_level'], 3)
        self.assertEqual(r_amb['canonical']['district_name'], '禹州市')
        self.assertIsNone(r_amb['canonical']['town_name'])
        self.assertEqual(len(r_amb['town_candidates']), 2)

    def test_multi_hop_township_lineage_and_history_api(self):
        # 2-generation evolution: 李楼乡 (2011) -> 李楼镇 (2021) -> 李楼街道 (current)
        r = self.index.resolve_record({
            'province_name': '河南省',
            'city_name': '洛阳市',
            'district_name': '洛龙区',
            'town_name': '李楼乡',
        })
        self.assertEqual(r['resolved_level'], 4)
        self.assertEqual(r['canonical']['town_name'], '李楼街道')
        self.assertEqual(len(r['lineage']), 2)
        self.assertEqual([e['from_name'] for e in r['lineage']], ['李楼乡', '李楼镇'])

        # History lookup on historical 9-digit township code returns connected lineage chain!
        hist = self.index.history('410311202')
        self.assertEqual([e['from_name'] for e in hist['lineage']], ['李楼乡', '李楼镇'])
        self.assertEqual([c['code'] for c in hist['current_candidates']], ['410311012000'])

    def test_address_match_distinguishes_1to1_upgrade_vs_n_to_1_whole_town_merge(self):
        # 1:1 township upgrade (小吕乡 -> 小吕镇): safe_conversion=True -> automatic historical conversion
        m_1to1 = self.index.match('河南省许昌市禹州市小吕乡')
        self.assertEqual(m_1to1['status'], 'historical')
        self.assertEqual(m_1to1['candidates'][0]['code'], '411081119000')
        self.assertTrue(m_1to1['candidates'][0]['automatic_conversion'])

        # N:1 whole-township merger (三堡乡 -> 漕运镇): safe_conversion=False, point_safe_merge=True
        # Bai match() blocks automatic permission widening (needs_review), while RUM resolve_record() resolves point!
        m_merge = self.index.match('江苏省淮安市淮安区三堡乡')
        self.assertEqual(m_merge['status'], 'needs_review')
        self.assertFalse(m_merge['candidates'][0]['automatic_conversion'])
        self.assertTrue(m_merge['candidates'][0]['evidence'][0]['point_safe_merge'])

        r_point = self.index.resolve_record({
            'province_name': '江苏省',
            'city_name': '淮安市',
            'district_name': '淮安区',
            'town_name': '三堡乡',
        })
        self.assertEqual(r_point['resolved_level'], 4)
        self.assertEqual(r_point['canonical']['town_name'], '漕运镇')

    def test_agreed_code_and_old_code_collision_410311107(self):
        r = self.index.resolve_record({
            'province_code': '45',
            'city_code': '4513',
            'district_code': '451302',
            'town_code': '451302101',
            'address': '广西壮族自治区来宾市兴宾区凤凰镇陈塘社区',
        })
        self.assertEqual(r['resolved_level'], 4)
        self.assertEqual(r['canonical']['town_name'], '凤凰镇')

        haier = self.index.resolve_record({
            'district_code': '410311',
            'town_code': '410311107',
            'province_name': '河南省',
            'city_name': '洛阳市',
            'district_name': '洛龙区',
            'town_name': '寇店镇',
        })
        self.assertEqual(haier['canonical']['town_name'], '寇店镇')

        tcl = self.index.resolve_record({
            'district_code': '410311',
            'town_code': '410311107',
            'province_name': '河南省',
            'city_name': '洛阳市',
            'district_name': '洛龙区',
            'town_name': '李楼镇',
        })
        self.assertEqual(tcl['canonical']['town_name'], '李楼街道')

    def test_fake_midea_65xxxx_sungrow_11_digit_and_no_business_redirect_in_statutory_layer(self):
        r = self.index.resolve_record({
            'gb_code_enabled': True,
            'province_code': '41',
            'district_code': '656052',
            'province_name': '河南省',
            'city_name': '许昌市',
            'district_name': '禹州市',
            'town_name': '小吕乡',
        })
        self.assertEqual(r['resolved_level'], 4)
        self.assertEqual(r['canonical']['town_name'], '小吕镇')

        sg = self.index.resolve_record({
            'district_code': '34022500000',
            'province_name': '安徽省',
            'city_name': '芜湖市',
            'district_name': '无为县',
            'address': '安徽省芜湖市无为县无城镇人民路1号',
        })
        self.assertEqual(sg['resolved_level'], 4)
        self.assertEqual(sg['canonical']['district_name'], '无为市')
        self.assertEqual(sg['canonical']['town_name'], '无城镇')

        # Business cross-district hosting (涧西区/辛店街道) is NOT baked into statutory regionCheck anymore;
        # regionCheck cleanly backs off to locked 涧西区 so ePlant PG mapping.region_aliases handles business redirects!
        hosted = self.index.resolve_record({
            'district_code': '410305',
            'province_name': '河南省',
            'city_name': '洛阳市',
            'district_name': '涧西区',
            'town_name': '辛店街道',
        })
        self.assertEqual(hosted['case'], 'case3')
        self.assertEqual(hosted['resolved_level'], 3)
        self.assertEqual(hosted['canonical']['district_name'], '涧西区')
        self.assertIsNone(hosted['canonical']['town_name'])

    def test_direct_town_cities_and_http_resolve_batch(self):
        jyg = self.index.resolve_record({
            'district_code': '620201',
            'town_code': '620201001000',
            'province_name': '甘肃省',
            'city_name': '嘉峪关市',
            'town_name': '雄关街道',
        })
        self.assertTrue(jyg['is_direct_town_city'])
        self.assertIsNone(jyg['canonical']['district_name'])
        self.assertEqual(jyg['canonical']['town_name'], '雄关街道')

        server = BoundedServer(('127.0.0.1', 0), self.index)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            body = json.dumps({'items': [
                {'district_code': '411081', 'town_code': '411081112', 'province_name': '河南省', 'town_name': '郭连镇'},
                {'province_name': '河南省', 'city_name': '许昌市', 'district_name': '禹州市', 'town_name': '009乡'},
            ]})
            conn.request('POST', '/api/divisions/resolve-batch', body=body.encode(),
                         headers={'Content-Type': 'application/json'})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
            self.assertEqual(data['count'], 2)
            self.assertEqual(data['results'][0]['canonical']['town_name'], '郭连镇')
            self.assertEqual(data['results'][1]['case'], 'case3')
            self.assertEqual(data['results'][1]['resolved_level'], 3)
            self.assertIsNone(data['results'][1]['canonical']['town_name'])
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
