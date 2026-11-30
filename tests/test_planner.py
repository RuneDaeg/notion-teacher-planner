import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from teacher_planner.cli import main, validate_recovery, verify_remote
from teacher_planner.client import Client, NotionError
from teacher_planner.install import Journal, install, locked, page_id
from teacher_planner.model import blueprint, config
from teacher_planner.timetable import apply_changes, changes, read_rows, text_property

ROOT = Path(__file__).resolve().parents[1]


class FakeNotion:
    """Stateful remote boundary: databases and sources deliberately have different IDs."""
    def __init__(self):
        self.objects = {}
        self.block_children = {}
        self.calls = []
        self.identity = str(uuid4())
        self.parent = str(uuid4())
        self.objects['/pages/' + self.parent] = {'id': self.parent}

    def request(self, method, path, payload=None):
        from urllib.parse import parse_qs, urlsplit
        self.calls.append((method, path, copy.deepcopy(payload)))
        if path == '/users/me':
            return {'id': self.identity}
        url = urlsplit(path)
        if url.path.startswith('/blocks/') and url.path.endswith('/children'):
            parent = url.path.split('/')[2]
            if method == 'GET':
                reference = self.objects.get('/blocks/' + parent, {}).get('synced_block', {}).get('synced_from')
                if reference:
                    parent = reference['block_id']
                query = parse_qs(url.query)
                offset = int(query.get('start_cursor', ['0'])[0])
                limit = int(query.get('page_size', ['100'])[0])
                ids = self.block_children.get(parent, [])
                end = offset + limit
                return {'object': 'list', 'results': [copy.deepcopy(self.objects['/blocks/' + id_]) for id_ in ids[offset:end]],
                        'has_more': end < len(ids), 'next_cursor': str(end) if end < len(ids) else None}
            if method == 'PATCH':
                for block in payload['children']:
                    self.validate_block_depth(block)
                rows = self.add_blocks(parent, payload['children'], payload.get('position'))
                return {'object': 'list', 'results': copy.deepcopy(rows), 'has_more': False, 'next_cursor': None}
        if method == 'PATCH' and path.startswith('/blocks/'):
            if 'synced_block' in payload:
                raise NotionError('Updating synced_block itself is unsupported', 400)
            self.objects[path].update(copy.deepcopy(payload))
            return copy.deepcopy(self.objects[path])
        if method == 'GET':
            return copy.deepcopy(self.objects[path])
        if method == 'POST':
            obj_id = str(uuid4())
            obj = {'id': obj_id, 'object': path.strip('/').rstrip('s'), 'url': 'https://www.notion.so/' + obj_id, **copy.deepcopy(payload)}
            if path == '/databases':
                ds = str(uuid4())
                obj['data_sources'] = [{'id': ds}]
                props = self.prop_schema(payload['initial_data_source']['properties'])
                self.objects['/data_sources/' + ds] = {'id': ds, 'properties': props}
                parent = payload.get('parent', {}).get('page_id')
                if parent:
                    self.add_reference(parent, obj_id, 'child_database', ''.join(x.get('text', {}).get('content', '') for x in payload.get('title', [])))
            if path == '/pages':
                for prop in obj['properties'].values():
                    prop['type'] = next(iter(prop))
                self.objects[path + '/' + obj_id] = obj
                parent = payload.get('parent', {}).get('page_id')
                if parent:
                    title = next((p['title'] for p in payload['properties'].values() if 'title' in p), [])
                    self.add_reference(parent, obj_id, 'child_page', ''.join(x.get('text', {}).get('content', '') for x in title))
                self.add_blocks(obj_id, payload.get('children', []))
                self.sync_reciprocal_values(obj, {})
            if path == '/views':
                if 'database_id' in payload:
                    obj['parent'] = {'type': 'database_id', 'database_id': payload['database_id']}
                else:
                    linked_id = str(uuid4())
                    obj['parent'] = {'type': 'database_id', 'database_id': linked_id}
                    created = payload['create_database']
                    parent = created['parent']['page_id']
                    position = created.get('position')
                    if position:
                        assert position['type'] == 'after_block'
                        position = {'type': 'after_block', 'after_block': {'id': position['block_id']}}
                    self.objects['/databases/' + linked_id] = {'id': linked_id, 'object': 'database', 'parent': created['parent'],
                                                              'data_sources': [{'id': payload['data_source_id']}]}
                    self.add_reference(parent, linked_id, 'child_database', payload['name'], position)
            self.objects[path + '/' + obj_id] = obj
            return copy.deepcopy(obj)
        if method == 'PATCH':
            obj = self.objects[path]
            props = copy.deepcopy(payload['properties'])
            if path.startswith('/data_sources/'):
                self.update_schema(obj, props)
            else:
                before = copy.deepcopy(obj['properties'])
                for prop in props.values():
                    prop['type'] = next(iter(prop))
                obj['properties'].update(props)
                self.sync_reciprocal_values(obj, before)
            return copy.deepcopy(obj)
        raise AssertionError((method, path))

    def validate_block_depth(self, block, depth=0):
        if depth > 2:
            raise NotionError('Too many nested block levels', 400)
        for child in block.get(block['type'], {}).get('children', []):
            self.validate_block_depth(child, depth + 1)

    def add_reference(self, parent, id_, kind, title, position=None):
        row = {'id': id_, 'object': 'block', 'type': kind, kind: {'title': title},
               'parent': {'type': 'page_id', 'page_id': parent}, 'has_children': False, 'in_trash': False}
        self.objects['/blocks/' + id_] = row
        self.insert_block_ids(parent, [id_], position)

    def insert_block_ids(self, parent, ids, position=None):
        siblings = self.block_children.setdefault(parent, [])
        mode = (position or {}).get('type', 'end')
        index = len(siblings)
        if mode == 'start':
            index = 0
        elif mode == 'after_block':
            index = siblings.index(position['after_block']['id']) + 1
        elif mode != 'end':
            raise AssertionError('Invalid append position')
        siblings[index:index] = ids
        if siblings and '/blocks/' + parent in self.objects:
            self.objects['/blocks/' + parent]['has_children'] = True

    def add_blocks(self, parent, blocks, position=None):
        rows = []
        for block in blocks:
            row = copy.deepcopy(block)
            kind = row['type']
            nested = row[kind].pop('children', [])
            id_ = str(uuid4())
            parent_kind = 'page_id' if '/pages/' + parent in self.objects else 'block_id'
            row.update(id=id_, object='block', parent={'type': parent_kind, parent_kind: parent},
                       has_children=bool(nested), in_trash=False)
            reference = row.get('synced_block', {}).get('synced_from')
            if reference:
                original = self.objects['/blocks/' + reference['block_id']]
                assert original['type'] == 'synced_block' and original['synced_block']['synced_from'] is None
                assert not nested
                row['has_children'] = original['has_children']
            self.objects['/blocks/' + id_] = row
            self.add_blocks(id_, nested)
            rows.append(row)
        self.insert_block_ids(parent, [row['id'] for row in rows], position)
        return rows

    def prop_schema(self, props):
        return {n: {'id': str(uuid4())[:8], 'type': next(iter(v)), **copy.deepcopy(v)} for n, v in props.items()}

    def update_schema(self, source, changes):
        for key, change in changes.items():
            old_name = next((name for name, prop in source['properties'].items() if prop['id'] == key), key)
            if set(change) == {'name'}:
                prop = source['properties'].pop(old_name)
                source['properties'][change['name']] = prop
                relation = prop.get('relation', {})
                if relation.get('type') == 'dual_property':
                    other = self.objects['/data_sources/' + relation['data_source_id']]['properties']
                    paired = next(p for p in other.values() if p['id'] == relation['dual_property']['synced_property_id'])
                    paired['relation']['dual_property']['synced_property_name'] = change['name']
                continue
            prop = self.prop_schema({key: change})[key]
            if old_name in source['properties']:
                prop['id'] = source['properties'][old_name]['id']
            relation = prop.get('relation', {})
            if relation.get('type') == 'dual_property' and not relation.get('dual_property'):
                target = self.objects['/data_sources/' + relation['data_source_id']]
                name = 'Related to ' + source['id']
                reverse = self.prop_schema({name: {'relation': {
                    'data_source_id': source['id'], 'type': 'dual_property',
                    'dual_property': {'synced_property_id': prop['id'], 'synced_property_name': key}}}})[name]
                target['properties'][name] = reverse
                relation['dual_property'] = {'synced_property_id': reverse['id'], 'synced_property_name': name}
            source['properties'][key] = prop

    def sync_reciprocal_values(self, page, before):
        ds = page.get('parent', {}).get('data_source_id')
        if not ds:
            return
        for name, definition in self.objects['/data_sources/' + ds]['properties'].items():
            relation = definition.get('relation', {})
            if relation.get('type') != 'dual_property' or name not in page['properties']:
                continue
            reverse_name = relation['dual_property']['synced_property_name']
            old = {v['id'] for v in before.get(name, {}).get('relation', [])}
            new = {v['id'] for v in page['properties'][name]['relation']}
            for related in old | new:
                prop = self.objects['/pages/' + related]['properties'].setdefault(reverse_name, {'type': 'relation', 'relation': []})
                prop['relation'] = [v for v in prop['relation'] if v['id'] != page['id']]
                if related in new:
                    prop['relation'].append({'id': page['id']})

    def pages(self, ds, filter_=None):
        # Fixtures contain one academic year. Returning all records is conservative
        # for duplicate detection and does not simulate Notion filter semantics.
        return [copy.deepcopy(v) for k, v in self.objects.items() if k.startswith('/pages/') and v.get('parent', {}).get('data_source_id') == ds]


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.json'
        self.c = config(ROOT / 'config.example.json')
        self.api = FakeNotion()

    def install(self):
        return install(self.api, self.c, self.api.parent, self.path)

    def test_complete_install_has_correct_relations_and_week_month(self):
        self.install()
        state = json.loads(self.path.read_text())
        self.assertEqual(16, len(state['databases']))
        self.assertEqual(105, sum(1 for v in state['objects'].values() if v.get('object') == 'view'))
        student_ds = state['databases']['students']['data_source_id']
        props = self.api.objects['/data_sources/' + student_ds]['properties']
        self.assertEqual(state['databases']['classes']['data_source_id'], props['학급']['relation']['data_source_id'])
        self.assertEqual([], verify_remote(self.api, state))
        for key, span in [('view:weekly', 'week'), ('view:monthly', 'month')]:
            view = self.api.objects['/views/' + state['objects'][key]['id']]
            self.assertEqual(span, view['configuration']['view_range'])
            self.assertEqual(state['databases']['agenda']['data_source_id'], view['data_source_id'])

    def test_second_install_creates_no_duplicates(self):
        self.install()
        count = len(self.api.objects)
        first_posts = sum(c[0] == 'POST' for c in self.api.calls)
        self.install()
        self.assertEqual(count, len(self.api.objects))
        self.assertEqual(first_posts, sum(c[0] == 'POST' for c in self.api.calls))

    def test_retry_monthly_tab_reuses_saved_weekly_container(self):
        request = self.api.request
        monthly_name = next(v['name'] for v in blueprint()['views'] if v['key'] == 'monthly')

        def reject_monthly_tab(method, path, payload=None):
            if method == 'POST' and path == '/views' and payload['name'] == monthly_name:
                state = json.loads(self.path.read_text())
                if state['pending']['key'] == 'home:monthly':
                    raise NotionError('Rejected monthly tab', 400)
            return request(method, path, payload)

        with patch.object(self.api, 'request', side_effect=reject_monthly_tab):
            with self.assertRaisesRegex(NotionError, 'Rejected monthly tab'):
                self.install()
        partial = json.loads(self.path.read_text())
        weekly = partial['objects']['home:weekly']
        self.assertNotIn('home:monthly', partial['objects'])
        self.api.calls.clear()
        self.install()
        state = json.loads(self.path.read_text())
        self.assertEqual(weekly, state['objects']['home:weekly'])
        self.assertEqual(weekly['parent'], state['objects']['home:monthly']['parent'])
        writes = [payload for method, path, payload in self.api.calls if method == 'POST' and path == '/views']
        monthly = next(payload for payload in writes if payload['name'] == monthly_name)
        self.assertEqual(weekly['parent']['database_id'], monthly['database_id'])
        self.assertNotIn('create_database', monthly)
        self.assertEqual([], verify_remote(self.api, state))

    def test_optional_modules_are_not_installed_when_disabled(self):
        self.c['modules'] = dict.fromkeys(self.c['modules'], False)
        self.install()
        state = json.loads(self.path.read_text())
        self.assertEqual(9, len(state['databases']))
        self.assertNotIn('attendance', state['databases'])

    def test_explicit_empty_demo_is_preserved(self):
        self.c['demo'] = False
        self.install()
        state = json.loads(self.path.read_text())
        self.assertFalse(any(k.startswith('seed:demo:') for k in state['objects']))

    def test_default_template_seeds_one_connected_example_in_the_homeroom(self):
        self.assertEqual('linked', self.c['demo'])
        self.assertEqual('basic', self.c['workflows']['preset'])
        self.c['classes'].insert(0, {'name': '2학년 4반', 'grade': 2, 'class_name': '4', 'homeroom': False})
        self.install()
        state = json.loads(self.path.read_text())
        objects = state['objects']
        self.assertEqual({'seed:demo:student', 'seed:demo:counseling'},
                         {key for key in objects if key.startswith('seed:demo:')})
        student_id = objects['seed:demo:student']['id']
        counseling_id = objects['seed:demo:counseling']['id']
        class_id = objects['seed:class:1']['id']
        student = self.api.objects['/pages/' + student_id]['properties']
        counseling = self.api.objects['/pages/' + counseling_id]['properties']
        self.assertEqual([{'id': student_id}], counseling['학생']['relation'])
        self.assertEqual([{'id': counseling_id}], student['상담 기록']['relation'])
        self.assertEqual([{'id': class_id}], student['학급']['relation'])
        self.assertEqual([{'id': student_id}], self.api.objects['/pages/' + class_id]['properties']['학생 명단']['relation'])
        self.assertEqual('도서관 이용 방법', counseling['주제']['rich_text'][0]['text']['content'])
        self.assertEqual('다음 독서 시간에 읽을 책 한 권을 골라 보기로 함.', counseling['합의 사항']['rich_text'][0]['text']['content'])
        self.assertEqual('종결', counseling['상태']['select']['name'])
        self.assertEqual(self.c['academic_year'], counseling['학년도']['number'])
        self.assertFalse(student['보관']['checkbox'])
        self.assertFalse(counseling['보관']['checkbox'])
        for name in ('lessons:자료', 'lessons:시간표', 'lessons:학급'):
            self.assertTrue(state['reciprocal_relations'][name]['complete'])
        self.assertEqual([], verify_remote(self.api, state))

    def test_sample_retry_reuses_student_in_first_teaching_class_without_homeroom(self):
        self.c['modules'] = dict.fromkeys(self.c['modules'], False)
        self.c['classes'][0]['homeroom'] = False
        request = self.api.request

        def reject_example(method, path, payload=None):
            if method == 'POST' and path == '/pages' and '상담일' in payload['properties']:
                raise NotionError('rate limit', 429)
            return request(method, path, payload)

        with patch.object(self.api, 'request', side_effect=reject_example), self.assertRaises(NotionError):
            self.install()
        before = json.loads(self.path.read_text())
        self.assertNotIn('seed:demo:counseling', before['objects'])
        original_student = before['objects']['seed:demo:student']['id']
        self.install()
        self.install()
        state = json.loads(self.path.read_text())
        self.assertEqual(9, len(state['databases']))
        students = self.api.pages(state['databases']['students']['data_source_id'])
        consultations = self.api.pages(state['databases']['counseling']['data_source_id'])
        self.assertEqual([original_student], [row['id'] for row in students])
        self.assertEqual(1, len(consultations))
        self.assertEqual([{'id': original_student}], consultations[0]['properties']['학생']['relation'])
        self.assertEqual([{'id': state['objects']['seed:class:0']['id']}], students[0]['properties']['학급']['relation'])

    def test_linked_sample_recovery_checks_identity_and_rechecks_before_completion(self):
        request = self.api.request

        def lose_sample_response(method, path, payload=None):
            result = request(method, path, payload)
            if method == 'POST' and path == '/pages' and (
                    '학생 ID' in payload['properties'] or '상담일' in payload['properties']):
                raise NotionError('lost response')
            return result

        def recover(page):
            with patch('teacher_planner.cli.Client', return_value=self.api), \
                    patch('sys.stderr', new=io.StringIO()), patch('sys.stdout', new=io.StringIO()):
                return main(['recover', '--state', str(self.path), '--id', page['id']])

        for source, form, bad_fields in [
                ('students', 'student', {'학생 ID': {'rich_text': []}, '학급': {'relation': []}}),
                ('counseling', 'counseling', {'학생': {'relation': [{'id': str(uuid4())}]}})]:
            with patch.object(self.api, 'request', side_effect=lose_sample_response), self.assertRaises(NotionError):
                self.install()
            state = json.loads(self.path.read_text())
            self.assertEqual('seed:demo:' + form, state['pending']['key'])
            remote_id = self.api.pages(state['databases'][source]['data_source_id'])[0]['id']
            page = self.api.objects['/pages/' + remote_id]
            for field, bad_value in bad_fields.items():
                before = self.path.read_bytes()
                with patch.dict(page['properties'], {field: bad_value}):
                    self.assertEqual(1, recover(page))
                self.assertEqual(before, self.path.read_bytes())
            self.assertEqual(0, recover(page))
            with patch.dict(page['properties'], bad_fields), self.assertRaisesRegex(ValueError, '연결 예시'):
                self.install()
            self.assertFalse(json.loads(self.path.read_text()).get('complete'))

        self.install()
        state = json.loads(self.path.read_text())
        self.assertTrue(state['complete'])
        for key in ('student', 'counseling'):
            sample_id = state['objects']['seed:demo:' + key]['id']
            del self.api.objects['/pages/' + sample_id]
        self.api.calls.clear()
        self.install()
        self.assertTrue(all(method == 'GET' for method, _, _ in self.api.calls))

    def test_sample_config_modes(self):
        path = self.path.with_name('config.json')
        del self.c['demo']
        path.write_text(json.dumps(self.c))
        self.assertEqual('linked', config(path)['demo'])
        del self.c['workflows']
        path.write_text(json.dumps(self.c))
        self.assertEqual('basic', config(path)['workflows']['preset'])
        for value in (False, True, 'linked'):
            self.c['demo'] = value
            path.write_text(json.dumps(self.c))
            loaded = config(path)
            self.assertEqual(value, loaded['demo'])
            self.assertNotIn('workflows', loaded)
        for value in (0, 1, None, 'true', 'all', []):
            self.c['demo'] = value
            path.write_text(json.dumps(self.c))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'demo'):
                config(path)

    def test_demo_rows_have_valid_student_relationships(self):
        self.c['demo'] = True
        self.c.pop('workflows')
        self.install()
        state = json.loads(self.path.read_text())
        self.assertIn('seed:demo:agenda', state['objects'])
        self.assertIn('seed:demo:submission', state['objects'])
        self.assertNotIn('workflow_plan', state)
        counseling = self.api.objects['/pages/' + state['objects']['seed:demo:counseling']['id']]
        self.assertEqual(state['objects']['seed:demo:student']['id'], counseling['properties']['학생']['relation'][0]['id'])
        self.assertEqual('예정', counseling['properties']['상태']['select']['name'])
        self.assertNotIn('주제', counseling['properties'])

    def test_config_or_parent_change_refused(self):
        self.install()
        self.c['academic_year'] += 1
        with self.assertRaisesRegex(ValueError, '다릅니다'):
            self.install()

    def test_ambiguous_write_is_journaled_and_blocks_retry(self):
        j = Journal(self.path, self.api)
        with patch.object(self.api, 'request', side_effect=NotionError('timeout')):
            with self.assertRaises(NotionError):
                j.create('root', '/pages', {'parent': {'page_id': self.api.parent}})
        reloaded = Journal(self.path, self.api)
        self.assertIn('pending', reloaded.data)
        with self.assertRaisesRegex(ValueError, '불확실'):
            reloaded.create('root', '/pages', {})

    def test_definitive_rejection_allows_retry(self):
        j = Journal(self.path, self.api)
        with patch.object(self.api, 'request', side_effect=NotionError('bad', 403)):
            with self.assertRaises(NotionError):
                j.create('root', '/pages', {})
        self.assertNotIn('pending', Journal(self.path, self.api).data)

    def test_process_lock_prevents_second_writer(self):
        with locked(self.path):
            with self.assertRaises(ValueError):
                with locked(self.path):
                    pass
        self.assertFalse(self.path.with_suffix('.lock').exists())

    def test_invalid_recovery_does_not_accept_unrelated_page(self):
        pending = {'endpoint': '/pages', 'payload': {'parent': {'page_id': 'A'}, 'properties': {'title': {'title': []}}}}
        with self.assertRaises(ValueError):
            validate_recovery(pending, {'parent': {'page_id': 'B'}})

    def test_import_updates_and_cancels_without_duplicate_rows(self):
        self.install()
        rows = read_rows(ROOT / 'examples/timetable.csv', self.c)
        state = json.loads(self.path.read_text())
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        first_count = len(self.api.objects)
        rows[0]['room'] = '202'
        rows[1]['status'] = '휴강'
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        self.assertEqual(first_count, len(self.api.objects))
        tt = self.api.pages(state['databases']['timetable']['data_source_id'])
        self.assertEqual(2, len(tt))
        self.assertEqual('202', text_property(tt[0], '교실'))
        agenda = self.api.pages(state['databases']['agenda']['data_source_id'])
        self.assertEqual('휴강', tt[1]['properties']['상태']['select']['name'])
        self.assertEqual([], agenda)
        self.assertTrue(all('업무·일정' not in page['properties'] for page in tt))
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows[:1]))
        self.assertEqual(2, len(self.api.pages(state['databases']['timetable']['data_source_id'])))

    def test_duplicate_remote_external_ids_fail_before_writes(self):
        self.install()
        rows = read_rows(ROOT / 'examples/timetable.csv', self.c)
        state = json.loads(self.path.read_text())
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        pages = self.api.pages(state['databases']['timetable']['data_source_id'])
        self.api.objects['/pages/' + str(uuid4())] = pages[0]
        calls_before = len(self.api.calls)
        with self.assertRaisesRegex(ValueError, '중복'):
            changes(self.api, self.c, state, rows)
        self.assertEqual(calls_before, len(self.api.calls))

    def test_partial_import_can_resume_existing_timetable(self):
        self.install()
        rows = read_rows(ROOT / 'examples/timetable.csv', self.c)
        state = json.loads(self.path.read_text())
        ops = changes(self.api, self.c, state, rows)
        apply_changes(self.api, self.path, ops[:1])
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        self.assertEqual([], self.api.pages(state['databases']['agenda']['data_source_id']))
        self.assertEqual(2, len(self.api.pages(state['databases']['timetable']['data_source_id'])))

    def test_import_preserves_manual_priority_and_archive_flag(self):
        self.install()
        rows = read_rows(ROOT / 'examples/timetable.csv', self.c)
        state = json.loads(self.path.read_text())
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        obj = self.api.request('POST', '/pages', {
            'parent': {'type': 'data_source_id', 'data_source_id': state['databases']['agenda']['data_source_id']},
            'properties': {'이름': {'title': [{'type': 'text', 'text': {'content': '수동 업무'}}]}}})
        props = self.api.objects['/pages/' + obj['id']]['properties']
        props['우선순위'] = {'type': 'select', 'select': {'name': 'P1 지금'}}
        props['보관'] = {'type': 'checkbox', 'checkbox': True}
        apply_changes(self.api, self.path, changes(self.api, self.c, state, rows))
        self.assertEqual('P1 지금', props['우선순위']['select']['name'])
        self.assertTrue(props['보관']['checkbox'])

    def test_remote_verification_detects_wrong_calendar_range(self):
        self.install()
        state = json.loads(self.path.read_text())
        view = self.api.objects['/views/' + state['objects']['view:weekly']['id']]
        view['configuration']['view_range'] = 'month'
        self.assertTrue(any('view:weekly' in issue for issue in verify_remote(self.api, state)))

    def test_csv_and_json_are_equivalent_and_use_seoul_offset(self):
        rows = read_rows(ROOT / 'examples/timetable.csv', self.c)
        self.assertEqual(rows, read_rows(ROOT / 'examples/timetable.json', self.c))
        self.assertTrue(rows[0]['date_range']['start'].endswith('+09:00'))

    def invalid_rows(self, mutate, pattern):
        data = json.loads((ROOT / 'examples/timetable.json').read_text())
        mutate(data)
        path = Path(self.temp.name) / 'rows.json'
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, pattern):
            read_rows(path, self.c)

    def test_duplicate_dated_slot_rejected(self):
        self.invalid_rows(lambda rows: rows.append(rows[0]), '중복')

    def test_overlapping_lessons_rejected(self):
        self.invalid_rows(lambda rows: rows[1].update(date=rows[0]['date'], start='09:30'), '겹칩니다')

    def test_unknown_class_rejected(self):
        self.invalid_rows(lambda rows: rows[0].update(class_name='없는 반'), '설정에 없는')

    def test_wrong_academic_year_rejected(self):
        self.invalid_rows(lambda rows: rows[0].update(date='2026-02-01'), '학년도')

    def test_end_before_start_rejected(self):
        self.invalid_rows(lambda rows: rows[0].update(end='08:00'), '종료')

    def test_plan_and_import_validation_need_no_token_or_network(self):
        with patch.dict('os.environ', {}, clear=True), patch('teacher_planner.cli.Client', side_effect=AssertionError('network')), patch('sys.stdout', new=io.StringIO()):
            self.assertEqual(0, main(['plan', '--config', str(ROOT / 'config.example.json')]))
            self.assertEqual(0, main(['import-timetable', str(ROOT / 'examples/timetable.csv'), '--config', str(ROOT / 'config.example.json')]))

    def test_notion_url_ignores_view_query(self):
        id_ = str(uuid4())
        self.assertEqual(id_, page_id('https://notion.so/Name-' + id_.replace('-', '') + '?v=' + str(uuid4())))

    def test_all_relations_and_view_properties_resolve(self):
        b = blueprint()
        dbs = {d['key']: d for d in b['databases']}
        for d in dbs.values():
            self.assertEqual(1, sum(v['type'] == 'title' for v in d['properties'].values()))
            for prop in d['properties'].values():
                if prop['type'] == 'relation':
                    self.assertIn(prop['target'], dbs)
        for v in b['views']:
            for name in v.get('show', []) + [v[k] for k in ('date', 'group') if k in v]:
                self.assertIn(name, dbs[v['source']]['properties'])


class ClientTests(unittest.TestCase):
    def test_request_uses_pinned_version_and_bearer(self):
        class Opener:
            def open(self, req, timeout):
                self.req = req
                return io.BytesIO(b'{"id":"ok"}')
        opener = Opener()
        client = Client('fake-test-token', opener=opener, sleep=lambda _: None)
        self.assertEqual('ok', client.request('GET', '/users/me')['id'])
        self.assertEqual('2026-03-11', opener.req.get_header('Notion-version'))
        self.assertEqual('Bearer fake-test-token', opener.req.get_header('Authorization'))

    def test_post_500_is_not_retried_and_does_not_leak_body(self):
        class Opener:
            count = 0
            def open(self, req, timeout):
                self.count += 1
                raise HTTPError(req.full_url, 500, 'error', {}, io.BytesIO(b'secret-student-text'))
        opener = Opener()
        with self.assertRaises(NotionError) as result:
            Client('fake', opener=opener, sleep=lambda _: None).request('POST', '/pages', {})
        self.assertEqual(1, opener.count)
        self.assertNotIn('secret-student-text', str(result.exception))

    def test_429_honors_retry_after(self):
        class Opener:
            count = 0
            def open(self, req, timeout):
                self.count += 1
                if self.count == 1:
                    raise HTTPError(req.full_url, 429, 'rate', {'Retry-After': '2'}, None)
                return io.BytesIO(b'{"id":"ok"}')
        delays = []
        opener = Opener()
        Client('fake', opener=opener, sleep=delays.append).request('POST', '/pages', {})
        self.assertEqual(2, opener.count)
        self.assertIn(2, delays)

    def test_query_paginates_all_results(self):
        client = Client('fake', sleep=lambda _: None)
        results = [{'results': [{'id': 'a'}], 'has_more': True, 'next_cursor': 'cursor'}, {'results': [{'id': 'b'}], 'has_more': False}]
        with patch.object(client, 'request', side_effect=results) as req:
            self.assertEqual(['a', 'b'], [r['id'] for r in client.pages('ds')])
        self.assertEqual('cursor', req.call_args_list[1].args[2]['start_cursor'])


if __name__ == '__main__':
    unittest.main()
