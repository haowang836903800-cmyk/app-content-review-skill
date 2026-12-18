import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('review', Path(__file__).parents[1] / 'scripts/feishu_review.py')
r = importlib.util.module_from_spec(spec); spec.loader.exec_module(r)


def snap(xml='<p id="b">每天查一次<del>实时</del></p><source id="v" token="t" name="v.mp4"/><img id="i" src="pic" name="p.png"/>'):
    s = r.inspect_document({'document': {'document_id': 'd', 'revision_id': 1, 'content': xml}})
    s.update(url='https://example.invalid/docx/d', comments_complete=True, comments=[])
    return s


def req():
    return {'project': 'doubao-app-peiyao', 'audience': 'isolated-test', 'campaign': '测试',
            'bf': '测试BF', 'target_version': 'v1', 'review_scope': ['text'], 'decision': 'revise',
            'coverage': {x: True for x in ['bf_matched', 'body_read', 'comments_read', 'required_links_checked']},
            'issues': [{'block_id': 'b', 'kind': 'text', 'category': '必须修改', 'quote': '每天查一次',
                        'problem': '测试问题', 'change': '测试改法', 'acceptance': '测试验收',
                        'evidence': '当前原句', 'rule_source': '测试BF'}]}


def card(issue):
    return {'comment_id': 'c', 'is_whole': False, 'relation': {'block_ids': [issue['block_id']]},
            'reply_list': {'replies': [{'content': {'elements': [{'text_run': {'text': issue['text']}}]}}]}}


class ReviewTest(unittest.TestCase):
    def test_outward_comment_is_plain_but_evidence_stays_internal(self):
        q = req(); q['issues'][0]['comment'] = '把口播改成每天查一次，字幕也一起改。\n\n补一段实际提醒的画面。'
        i = r.prepare(snap(), q)['issues'][0]
        self.assertEqual(i['text'], q['issues'][0]['comment'])
        self.assertEqual(i['rule_source'], '测试BF')
        self.assertEqual(i['acceptance'], '测试验收')
        self.assertNotIn(i['marker'], i['text'])
        self.assertEqual(r.prepare(snap(), req())['issues'][0]['text'], '测试改法')

    def test_outward_metadata_is_rejected(self):
        for text in ['复核标准：字幕一致', '依据: BF', '[APP审稿:123]',
                     '[APP复审:123]', '【必须修改】改字幕', '验收标准：改完', '原句：每天查一次', '建议\n原文: 每天查一次']:
            q = req(); q['issues'][0]['comment'] = text
            with self.assertRaises(ValueError): r.prepare(snap(), q)

    def test_old_or_edited_plan_is_rejected_before_network(self):
        p = r.prepare(snap(), req())
        for key, value in [('schema_version', 2), ('text', '依据：旧格式')]:
            bad = copy.deepcopy(p)
            if key == 'text': bad['issues'][0][key] = value
            else: bad[key] = value
            with tempfile.TemporaryDirectory() as d, patch.object(r, 'comments') as api:
                with self.assertRaises(ValueError): r.apply_plan(bad, Path(d)/'receipt.json')
                api.assert_not_called()

    def test_dedup_requires_exact_anchor_and_root_body(self):
        i = r.prepare(snap(), req())['issues'][0]
        wrong = card(i); wrong['relation']['block_ids'] = ['b-other']
        quoted = card(i)
        quoted['reply_list']['replies'].insert(0, {'content': {'elements': [{'text': '别的问题'}]}})
        whole = card(i); whole['is_whole'] = True
        deleted = card(i); deleted['relation']['content_deleted'] = True
        self.assertEqual(r.matching_comments([wrong, quoted, whole, deleted], i), [])

    def test_legacy_marker_is_recognized_only_at_correct_anchor(self):
        i = r.prepare(snap(), req())['issues'][0]; c = card(i)
        c['reply_list']['replies'][0]['content']['elements'][0]['text_run']['text'] = '旧意见\n' + i['marker']
        c['relation'] = {'relation': json.dumps({'positionInfo': {'blockID': 'b'}})}
        self.assertEqual(r.matching_comments([c], i), [c])
        c['relation'] = {'relation': json.dumps({'positionInfo': {'blockID': 'b-other'}})}
        self.assertEqual(r.matching_comments([c], i), [])

    def test_timeout_that_landed_is_reconciled_without_another_write(self):
        p = r.prepare(snap(), req()); c = card(p['issues'][0])
        with tempfile.TemporaryDirectory() as d, patch.object(r, 'comments', side_effect=[[], [c]]), patch.object(r, 'fetch', return_value=snap()), patch.object(r, 'cli', side_effect=TimeoutError) as api:
            with self.assertRaises(TimeoutError): r.apply_plan(p, Path(d)/'a.json')
            self.assertEqual(r.apply_plan(p, Path(d)/'b.json')['results'][0]['status'], 'already_exists')
            self.assertEqual(api.call_count, 1)

    def test_ambiguous_existing_comments_stop_without_write(self):
        p = r.prepare(snap(), req()); c = card(p['issues'][0])
        with tempfile.TemporaryDirectory() as d, patch.object(r, 'comments', return_value=[c, copy.deepcopy(c)]), patch.object(r, 'cli') as api:
            with self.assertRaises(RuntimeError): r.apply_plan(p, Path(d)/'a.json')
            api.assert_not_called()

    def test_zero_issue_pass_is_local_and_writes_nothing(self):
        q = req(); q.update(decision='pass', issues=[])
        p = r.prepare(snap(), q)
        with tempfile.TemporaryDirectory() as d, patch.object(r, 'cli') as api, patch.object(r, 'comments') as c:
            out = r.apply_plan(p, Path(d)/'receipt.json')
            self.assertEqual(out['status'], 'no_comments_needed'); api.assert_not_called(); c.assert_not_called()

    def test_no_forced_revise_when_no_issue(self):
        q=req();q['issues']=[]
        with self.assertRaises(ValueError): r.prepare(snap(),q)

    def test_pass_cannot_hide_blocking_gap(self):
        q=req();q.update(decision='pass',issues=[],blocking_gaps=['未取得成片'])
        with self.assertRaises(ValueError):r.prepare(snap(),q)

    def test_scope_and_project_are_checked(self):
        q=req();q['project']='doubao-phone'
        with self.assertRaises(ValueError):r.prepare(snap(),q)
        q=req();q['review_scope']=['video']
        with self.assertRaises(ValueError):r.prepare(snap(),q)

    def test_deleted_quote_is_not_current(self):
        q=req();q['issues'][0]['quote']='实时'
        with self.assertRaises(ValueError):r.prepare(snap(),q)

    def test_comment_wrappers_do_not_invalidate_real_content(self):
        a=snap('<p id="b">甲<b>乙</b>丙</p>')
        b=snap('<p id="b" comment-refs="c"><span comment-refs="c">甲<b>乙</b></span>丙</p>')
        self.assertEqual(a['content_hash'],b['content_hash'])
        self.assertEqual(a['blocks']['b']['hash'],b['blocks']['b']['hash'])

    def test_actual_style_or_text_change_changes_hash(self):
        a=snap('<p id="b">甲<b>乙</b>丙</p>')
        for xml in ['<p id="b">甲乙丙</p>','<p id="b">甲<b>丁</b>丙</p>']:
            self.assertNotEqual(a['content_hash'],snap(xml)['content_hash'])

    def test_pagination_fails_if_cursor_missing_or_repeated(self):
        for values in [[{'items':[], 'has_more':True}],
                       [{'items':[], 'has_more':True,'page_token':'x'},{'items':[],'has_more':True,'page_token':'x'}]]:
            with patch.object(r,'cli',side_effect=values), self.assertRaises(RuntimeError):
                r.paginate('+list-comments')

    def test_replies_are_fully_fetched(self):
        pages=[{'items':[{'comment_id':'c','has_more':True}],'has_more':False},
               {'items':[{'reply_id':'1'}],'has_more':True,'page_token':'p'},
               {'items':[{'reply_id':'2'}],'has_more':False}]
        with patch.object(r,'cli',side_effect=pages):
            c=r.comments('url');self.assertEqual(len(c[0]['reply_list']['replies']),2)

    def test_real_change_stops_before_write(self):
        p=r.prepare(snap(),req())
        with tempfile.TemporaryDirectory() as d, patch.object(r,'comments',return_value=[]), patch.object(r,'fetch',return_value=snap('<p id="b">改过了</p>')), patch.object(r,'cli') as api:
            with self.assertRaises(RuntimeError):r.apply_plan(p,Path(d)/'out.json')
            api.assert_not_called()

    def test_success_requires_correct_anchor_and_repeat_is_noop(self):
        s=snap();p=r.prepare(s,req());c=card(p['issues'][0])
        with tempfile.TemporaryDirectory() as d, patch.object(r,'comments',side_effect=[[],[c],[c]]), patch.object(r,'fetch',return_value=s),patch.object(r,'cli',return_value={'id':'c'}) as api:
            self.assertEqual(r.apply_plan(p,Path(d)/'a.json')['results'][0]['status'],'verified')
            self.assertEqual(r.apply_plan(p,Path(d)/'b.json')['results'][0]['status'],'already_exists')
            self.assertEqual(api.call_count,1)

    def test_timeout_needs_reconciliation_not_blind_retry(self):
        p=r.prepare(snap(),req())
        with tempfile.TemporaryDirectory() as d, patch.object(r,'comments',return_value=[]),patch.object(r,'fetch',return_value=snap()),patch.object(r,'cli',side_effect=TimeoutError) as api:
            f=Path(d)/'a.json'
            with self.assertRaises(TimeoutError):r.apply_plan(p,f)
            self.assertEqual(api.call_count,1)
            self.assertEqual(json.loads(f.read_text())['results'][0]['status'],'needs_reconciliation')

    def test_whole_document_anchor_is_not_success(self):
        p=r.prepare(snap(),req());c=card(p['issues'][0]);c['is_whole']=True
        with tempfile.TemporaryDirectory() as d,patch.object(r,'comments',side_effect=[[],[c]]),patch.object(r,'fetch',return_value=snap()),patch.object(r,'cli',return_value={}):
            with self.assertRaises(RuntimeError):r.apply_plan(p,Path(d)/'a.json')

    def test_image_bound_to_current_bytes_and_block(self):
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/'p.png';f.write_bytes(b'fixture')
            q=req();q['review_scope']=['image'];i=q['issues'][0]
            i.update(block_id='i',kind='image',media={'token':'pic','path':str(f),'sha256':r.file_digest(f),'filename':'p.png','version':'v1','review_method':'原图'})
            i.pop('quote');r.prepare(snap(),q)
            f.write_bytes(b'changed')
            with self.assertRaises(ValueError):r.prepare(snap(),q)

    def test_video_time_source_and_audio_guard(self):
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/'v.mp4';f.write_bytes(b'fixture')
            q=req();q['review_scope']=['video'];i=q['issues'][0];i.pop('quote')
            i.update(block_id='v',kind='video',start_seconds=1,end_seconds=3,media={'token':'t','path':str(f),'sha256':r.file_digest(f),'filename':'v.mp4','version':'v1','duration_seconds':10,'review_method':'抽帧','audio_listened':False})
            p = r.prepare(snap(),q)
            self.assertEqual(p['issues'][0]['text'], 'v1 00:01–00:03：测试改法')
            self.assertNotIn('v.mp4', p['issues'][0]['text'])
            i['comment'] = '原句：实时提醒'
            with self.assertRaises(ValueError):r.prepare(snap(),q)
            i.pop('comment')
            i['requires_audio']=True
            with self.assertRaises(ValueError):r.prepare(snap(),q)
            i['requires_audio']=False;i['end_seconds']=11
            with self.assertRaises(ValueError):r.prepare(snap(),q)
            i['end_seconds']=float('nan')
            with self.assertRaises(ValueError):r.prepare(snap(),q)
            i['end_seconds']=3;i['media']['token']='other'
            with self.assertRaises(ValueError):r.prepare(snap(),q)

    def test_frame_asr_only_is_not_full_video_pass(self):
        q=req();q.update(decision='pass',issues=[],review_scope=['video'])
        q['coverage']['videos']=[{'continuous_viewed':False,'audio_listened':False}]
        with self.assertRaises(ValueError):r.prepare(snap(),q)


class TopicCheckTests(unittest.TestCase):
    def test_exact_and_extra(self):
        got = r.check_topics(["#家里小事", "省时间"], ["省时间", "#记录", "#家里小事"], True)
        self.assertEqual(got["status"], "matched")
        self.assertEqual(got["other_observed"], ["#记录"])

    def test_homophone_is_not_a_match(self):
        got = r.check_topics(["#打开新世界"], ["#打开新世届"], True)
        self.assertEqual(got["missing"], ["#打开新世界"])
        self.assertEqual(got["status"], "missing_required")

    def test_duplicate_or_substring_cannot_cover_another_label(self):
        got = r.check_topics(["#日常", "#日常片段"], ["#日常片段", "#日常片段"], True)
        self.assertEqual(got["missing"], ["#日常"])

    def test_partial_view_is_not_a_missing_tag(self):
        got = r.check_topics(["#日常", "#修理"], ["#日常"])
        self.assertEqual(got["status"], "needs_evidence")
        self.assertEqual(got["missing"], [])
        self.assertEqual(got["unverified"], ["#修理"])

    def test_invalid_input_is_not_a_pass(self):
        for req, got, done in [([], [], True), (["A"], None, True), (["A"], ["#"], True),
                               (["A"], ["#A#B"], True), (["A"], ["A"], "false")]:
            with self.assertRaises(ValueError):
                r.check_topics(req, got, done)

    def test_topic_cli_local_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tags.json"
            p.write_text(json.dumps({"required":["#A"], "observed":[], "complete":True}))
            with patch.object(r, "cli", side_effect=AssertionError), patch.object(
                    r.sys, "argv", ["review", "topics", "--input", str(p)]), patch("builtins.print") as out:
                r.main()
                self.assertEqual(json.loads(out.call_args[0][0])["missing"], ["#A"])


class TestAttachmentThreads(unittest.TestCase):
    def setUp(self):
        self.s = snap('<source id="v2" name="same.mp4"/><source id="v1" name="same.mp4"/><p id="p">正文</p>')
        self.s.update(comments_complete=True, comments=[{
            'comment_id': 'c', 'is_solved': True,
            'extra': {'content_anchor_id': 'v1'},
            'relation': {'relation': json.dumps({'doc': {'positionInfo': {'blockID': 'v1'}}})},
        }])

    def test_same_file_name_different_blocks(self):
        self.assertEqual(r.attachment_threads(self.s)['attachments'], {'v2': [], 'v1': ['c']})

    def test_conflicting_anchor_is_not_a_version(self):
        self.s['comments'][0]['extra']['content_anchor_id'] = 'v2'
        self.assertEqual(r.attachment_threads(self.s), {
            'attachments': {'v2': [], 'v1': []}, 'other_or_uncertain': ['c']})

    def test_deleted_whole_text_and_missing_are_separate(self):
        self.s['comments'][0]['relation']['content_deleted'] = True
        self.s['comments'].extend([
            {'comment_id': 'd', 'is_whole': True, 'extra': {'content_anchor_id': 'v2'}},
            {'comment_id': 'e', 'relation': {'block_ids': ['p']}},
            {'comment_id': 'f', 'relation': {'block_ids': ['gone']}},
            {'comment_id': 'g', 'quote': 'same.mp4'}])
        self.assertEqual(r.attachment_threads(self.s)['other_or_uncertain'], list('cdefg'))

    def test_incomplete_snapshot_and_replies(self):
        self.s['comments_complete'] = False
        with self.assertRaises(ValueError):
            r.attachment_threads(self.s)
        self.s['comments_complete'] = True
        self.s['comments'][0]['reply_list'] = {'has_more': True}
        with self.assertRaises(ValueError):
            r.attachment_threads(self.s)

    def test_nested_reply_pagination(self):
        pages = [{'items': [{'comment_id': 'c', 'reply_list': {'has_more': True}}]},
                 {'items': ['first'], 'has_more': True, 'page_token': 'next'},
                 {'items': ['last'], 'has_more': False}]
        with patch.object(r, 'cli', side_effect=pages):
            self.assertEqual(r.comments('url')[0]['reply_list']['replies'], ['first', 'last'])

    def test_offline_attachment_cli(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'snap.json'
            p.write_text(json.dumps(self.s))
            with patch.object(r, 'cli', side_effect=AssertionError), patch.object(
                    r.sys, 'argv', ['review', 'attachments', '--snapshot', str(p)]), patch('builtins.print') as out:
                self.assertEqual(r.main(), None)
                result = json.loads(out.call_args[0][0])
                self.assertEqual(result['attachments']['v1'], ['c'])
                self.assertNotIn('same.mp4', str(result))


class TopicComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tags = ["#画册", "#春日展览"]
        self.ok = {"observed": self.tags, "complete": True}
        self.typo = {"observed": ["画册", "#春日展览会"], "complete": True}

    def test_missing_at_publication(self):
        out = r.compare_topics(self.tags, self.ok, self.typo, True)
        self.assertEqual(out["missing_only_at_publish"], ["#春日展览"])
        self.assertEqual(out["missing_only_in_draft"], [])
        self.assertEqual(out["published"]["other_observed"], ["#春日展览会"])

    def test_old_draft_gap_does_not_transfer(self):
        out = r.compare_topics(self.tags, self.typo, self.ok, True)
        self.assertEqual(out["missing_only_in_draft"], ["#春日展览"])
        self.assertEqual(out["published"]["status"], "matched")

    def test_shared_gap_only_counted_once(self):
        out = r.compare_topics(self.tags, self.typo, self.typo, True)
        self.assertEqual(out["missing_in_both"], ["#春日展览"])
        self.assertEqual(out["missing_only_at_publish"], [])

    def test_incomplete_either_side(self):
        for a, b in ((self.typo, self.ok), (self.ok, self.typo)):
            unknown = dict(a, complete=False)
            for first, second in ((unknown, b), (b, unknown)):
                out = r.compare_topics(self.tags, first, second, True)
                self.assertFalse(out["comparable"])
                self.assertNotIn("missing_in_both", out)

    def test_unverified_work_is_separate(self):
        out = r.compare_topics(self.tags, self.typo, self.ok)
        self.assertFalse(out["comparable"])
        self.assertNotIn("missing_only_in_draft", out)
        with self.assertRaises(ValueError):
            r.compare_topics(self.tags, self.typo, self.ok, "false")
        with self.assertRaises(ValueError):
            r.compare_topics(self.tags, self.typo, {}, True)

    def test_diff_cli_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pair.json"
            payload = json.dumps(dict(required=self.tags, draft=self.ok,
                                      published=self.ok, same_work=True))
            path.write_text(payload, encoding="utf-8")
            with patch("sys.argv", ["review", "topic-diff", "--input", str(path)]), patch("builtins.print") as out:
                r.main()
            result = json.loads(out.call_args[0][0])
            self.assertTrue(result["comparable"])
            self.assertEqual(result["missing_in_both"], [])
            self.assertEqual(path.read_text(encoding="utf-8"), payload)


class TablePositionTests(unittest.TestCase):
    def setUp(self):
        self.xml = ('<table id="t"><thead><tr><th>方向</th><th>计划</th></tr></thead>'
                    '<tbody><tr><td>甲</td><td><p id="a">三份</p></td></tr>'
                    '<tr><td>乙</td><td><p id="b"><b>三份</b></p></td></tr></tbody></table>')
        self.card = {"comment_id": "one", "quote": "三份", "extra": {"content_anchor_id": "b"}}

    def locate(self, xml=None):
        return r.table_comments(dict(raw_xml=xml or self.xml, comments_complete=True,
                                     comments=[self.card]))

    def test_repeat_value_uses_anchor_and_counts_header(self):
        found = self.locate()["located"]
        self.assertEqual(found, [dict(comment_id="one", row=3, column=2, table_id="t", block_id="b")])
        self.assertNotIn("三份", str(found))

    def test_no_quote_fallback(self):
        self.card.pop("extra")
        self.assertEqual(self.locate()["other_or_uncertain"], ["one"])
        self.card["relation"] = {"relation": json.dumps({"block_ids": ["a", "b"]})}
        self.assertFalse(self.locate()["located"])

    def test_merged_and_uneven_tables(self):
        for change in ['<td colspan="2">', '<td rowspan="2">', '<td></td><td>']:
            self.assertFalse(self.locate(self.xml.replace("<td>甲", change + "甲"))["located"])

    def test_full_width_title_above_regular_cells(self):
        xml = self.xml.replace("<thead>", '<thead><tr><th colspan="2" id="h">标题</th></tr>')
        self.assertEqual(self.locate(xml)["located"][0]["row"], 4)
        self.card["extra"]["content_anchor_id"] = "h"
        self.assertFalse(self.locate(xml)["located"])

    def test_nested_or_deleted(self):
        for wrapper in ["del", "table"]:
            self.assertFalse(self.locate(f"<{wrapper}>{self.xml}</{wrapper}>")["located"])
        self.assertFalse(self.locate(self.xml.replace('<p id="b">', '<del><p id="b">')
                                     .replace('</b></p>', '</b></p></del>'))["located"])

    def test_duplicate_ids_and_stale_relations(self):
        self.assertFalse(self.locate(self.xml + '<p id="b"/>')["located"])
        self.card["relation"] = {"content_deleted": True}
        self.assertFalse(self.locate()["located"])

    def test_incomplete_snapshot(self):
        with self.assertRaises(ValueError):
            r.table_comments({})
        self.card["reply_list"] = {"has_more": True}
        with self.assertRaises(ValueError):
            self.locate()

    def test_table_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "snapshot.json"
            data = json.dumps(dict(raw_xml=self.xml, comments_complete=True, comments=[self.card]))
            p.write_text(data, encoding="utf-8")
            with patch("sys.argv", ["review", "table-comments", "--snapshot", str(p)]), patch("builtins.print") as out:
                r.main()
            self.assertEqual(json.loads(out.call_args[0][0])["located"][0]["row"], 3)
            self.assertEqual(p.read_text(encoding="utf-8"), data)


if __name__=='__main__': unittest.main()
