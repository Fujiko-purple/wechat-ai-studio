'''tests.access · 纯函数层：正文规范化、消息身份、媒体标记、发送安全闸。

覆盖：normalize_content 幂等与零宽清理 / make_msg_uid 稳定性·源端 ID·svr 分支·哈希数组顺序 /
      身份版本常量 / 身份冲突判定 / media 标记识别与 media_meta（不含字节）/ sender_safety 三种拒绝码。
对应母文档 §5.3.1、§5.3.2、§17.3；docs/contracts/access-event.md。

本文件不碰数据库：纯函数全部可以直接喂假数据。
可直接运行：python tests/access/test_normalize.py
'''
from __future__ import annotations

import json
import sys
import traceback
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from wxbot_studio.access import media, normalize, sender_safety  # noqa: E402

ZW = '\u200b\u200c\u200d\u2060\ufeff'


# ---------------------------------------------------------------------------
# normalize_content
# ---------------------------------------------------------------------------
def test_normalize_removes_zero_width_and_bom():
    '''零宽字符与 BOM 一律删干净（它们不可见却会改哈希）。'''
    assert normalize.normalize_content('a' + ZW + 'b') == 'ab'
    assert normalize.normalize_content('\ufeff你好') == '你好'
    assert normalize.normalize_content('你\u200b好\u200d世界') == '你好世界'


def test_normalize_unifies_newlines():
    '''CRLF / CR / Unicode 行分隔符 / NEL 统一成 \\n。'''
    assert normalize.normalize_content('a\r\nb\rc\u2028d\u2029e\u0085f') == 'a\nb\nc\nd\ne\nf'


def test_normalize_collapses_whitespace():
    '''横向空白折叠成单空格，空行折叠，首尾空白去掉。'''
    assert normalize.normalize_content('a   b\t\tc') == 'a b c'
    assert normalize.normalize_content('a \n \n b') == 'a\nb'
    assert normalize.normalize_content('  两边有空格  ') == '两边有空格'
    # \u3000 是全角空格，NFKC 之后就是普通空格，应被折叠。
    assert normalize.normalize_content('a\u3000\u3000b') == 'a b'


def test_normalize_nfkc_folds_compat_chars():
    '''NFKC：全角字母数字与全角标点归一并（同一条消息不该因为输入法不同变成两个身份）。'''
    assert normalize.normalize_content('Ａ１，：') == 'A1,:'
    assert normalize.normalize_content('[表情包：粉狗委屈]') == '[表情包:粉狗委屈]'


def test_normalize_empty_inputs():
    '''None / 空串 / 纯空白都归为空串（不必特判调用方）。'''
    assert normalize.normalize_content(None) == ''
    assert normalize.normalize_content('') == ''
    assert normalize.normalize_content(' \u200b\t\r\n ') == ''


def test_normalize_is_idempotent():
    '''幂等：再规范化一次结果不变（身份哈希的前提）。'''
    samples = [
        '  a' + ZW + '  b\r\nc  \n\n\n d  ',
        '你好，世界！\u3000\u3000  第二行',
        '[图片]',
        '   ',
        '',
        'a\u2028b\u2029c\u0085d',
    ]
    for raw in samples:
        once = normalize.normalize_content(raw)
        twice = normalize.normalize_content(once)
        assert_once = once == twice
        assert assert_once, (raw, once, twice)
    # 规范化结果里不应再残留零宽或首尾空白。
    for raw in samples:
        out = normalize.normalize_content(raw)
        assert out == out.strip()
        for ch in ZW:
            assert ch not in out, (ch, out)


def test_normalize_golden_vector():
    '''冻结一个样本的规范化结果（改算法就会打断这条，逼着人升 identity_version）。'''
    raw = '  a' + '\u200b' + '  b\r\nc  \n\n\n d  '
    assert normalize.normalize_content(raw) == 'a b\nc\nd'


# ---------------------------------------------------------------------------
# make_msg_uid
# ---------------------------------------------------------------------------
def _uid(**kw):
    base = dict(
        group_wx_id='90000001@chatroom',
        sender_wxid='wxid_abc',
        ts_ms=1790271468000,
        msg_type='text',
        content='你好，世界',
        source_local_id='m:90000001@chatroom:1790271468:成员乙:00821294df35',
    )
    base.update(kw)
    return normalize.make_msg_uid(**base)


def test_identity_version_constants_agree():
    '''字符串 token 与整数列必须一一对应（列是 INTEGER，哈希里用 token）。'''
    assert normalize.IDENTITY_VERSION == 'msgid-v1'
    assert normalize.IDENTITY_VERSION_NUMBER == 1
    assert normalize.IDENTITY_VERSION_NUMBERS[normalize.IDENTITY_VERSION] == 1
    assert _uid().identity_version == normalize.IDENTITY_VERSION
    assert _uid().identity_version_number == 1


def test_make_msg_uid_is_stable():
    '''同输入同结果（这是重放幂等的基础）。'''
    first = _uid().msg_uid
    second = _uid().msg_uid
    assert first == second
    assert first.startswith('h1:')
    assert len(first) == len('h1:') + 32
    assert _uid().uid_kind == 'local'


def test_make_msg_uid_source_local_id_changes_result():
    '''source_local_id 参与哈希：不同源端行 ID 必然不同身份（§5.3.1-5）。'''
    a = _uid(source_local_id='rest:10').msg_uid
    b = _uid(source_local_id='rest:11').msg_uid
    assert a != b
    # 没有 source_local_id 时 uid_kind 必须是 hash，并给出 §5.3.1-6 的风险提示。
    no_local = _uid(source_local_id='')
    assert no_local.uid_kind == 'hash'
    assert '5.3.1-6' in no_local.conflict_hint
    assert no_local.msg_uid != a


def test_make_msg_uid_server_id_branch():
    '''server_id 为正整数走 svr 分支，且完全不看群（不参与哈希）。'''
    r1 = _uid(server_id=12345)
    assert r1.msg_uid == 'svr:12345'
    assert r1.uid_kind == 'svr'
    assert '5.3.1-2' in r1.conflict_hint
    # 字符串形态的正整数也认；换群不改变 svr 身份（正因为如此才必须校验 group_scope_id）。
    assert _uid(server_id='12345', group_wx_id='another@chatroom').msg_uid == 'svr:12345'


def test_make_msg_uid_server_id_not_positive_falls_back():
    '''0 / 负数 / 非数字 / bool 都不算 server_id，必须退回备用身份。'''
    for bad in (0, -1, 'abc', '', True, False, None):
        r = _uid(server_id=bad)
        assert r.uid_kind == 'local', (bad, r)
        assert r.msg_uid.startswith('h1:'), (bad, r)


def test_hash_input_order_is_fixed():
    '''哈希数组顺序写死：每个坑位改一个值都必须换身份，且 JSON 形态可逐字断言。'''
    payload = normalize.identity_hash_input(
        group_wx_id='g', sender_wxid='s', ts_ms=1, msg_type='text', content='c',
    )
    assert payload == ['msgid-v1', 'g', 's', 1, 'text', 'c', '', '', '']
    assert normalize.HASH_INPUT_ORDER == (
        'identity_version', 'group_wx_id', 'sender_wxid', 'ts_ms', 'msg_type',
        'normalized_content', 'quote_uid', 'media_content_hash', 'source_local_id',
    )
    assert normalize.identity_json(payload) == '["msgid-v1","g","s",1,"text","c","","",""]'

    base = _uid().msg_uid
    variants = [
        dict(group_wx_id='other@chatroom'),
        dict(sender_wxid='wxid_other'),
        dict(ts_ms=1790271468001),
        dict(msg_type='image'),
        dict(content='你好，世界！'),
        dict(quote_uid='h1:deadbeef'),
        dict(media_content_hash='abc123'),
        dict(source_local_id='rest:99'),
    ]
    seen = {base}
    for kw in variants:
        uid = _uid(**kw).msg_uid
        assert uid != base, ('字段没参与哈希', kw)
        seen.add(uid)
    assert len(seen) == len(variants) + 1
    # 顺序也有意义：把两个字段的值互换必须换身份。
    a = _uid(group_wx_id='aa', sender_wxid='bb').msg_uid
    b = _uid(group_wx_id='bb', sender_wxid='aa').msg_uid
    assert a != b


def test_make_msg_uid_uses_normalized_content():
    '''正文先规范化再入哈希：多余空白/零宽不会分裂身份（同规范化结果 = 同身份）。'''
    a = _uid(content='  你好，世界  ').msg_uid
    b = _uid(content='\u200b你好,世界').msg_uid
    assert a == b


def test_make_msg_uid_rejects_bad_input():
    '''缺群 / 缺类型 / 非正时间：宁可抛错也不产出错身份。'''
    for kw in (dict(group_wx_id=''), dict(msg_type=''), dict(ts_ms=0), dict(ts_ms=-1)):
        try:
            _uid(**kw)
        except ValueError:
            continue
        raise AssertionError('应当抛 ValueError: ' + repr(kw))


def test_make_msg_uid_golden_vector():
    '''冻死一个样本的 msg_uid：改算法必须同时改这条与 IDENTITY_VERSION。'''
    assert _uid().msg_uid == 'h1:f6511c788c7be28ac65e819e07a831e9'


def test_detect_identity_conflict():
    '''§5.3.1-2：同身份落不同群判冲突；未知（None）不判冲突但也别当一致。'''
    assert normalize.detect_identity_conflict(1, 1) is False
    assert normalize.detect_identity_conflict(1, 2) is True
    assert normalize.detect_identity_conflict('1', 1) is False
    assert normalize.detect_identity_conflict(None, 2) is False
    assert normalize.detect_identity_conflict(1, None) is False
    assert normalize.detect_identity_conflict('', 2) is False


# ---------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------
def test_detect_media_kind_real_v3_samples():
    '''用 v3 真库里的实际标记测识别规则。'''
    cases = {
        '[图片]': 'image',
        '[表情包]': 'sticker',
        '[表情包：粉狗委屈]': 'sticker',
        '[表情:嫌弃]': 'sticker',
        '[视频]': 'video',
        '[语音消息 - 转文字失败: Silk 解码失败]': 'voice',
        '[文件]': 'file',
        '<wxgf src="x">': 'wxgf',
    }
    for text, kind in cases.items():
        assert media.detect_media_kind(text) == kind, (text, media.detect_media_kind(text))


def test_detect_media_kind_ignores_text():
    '''文本表情（[愉快]/[旺柴]）与带引用的文字都不算媒体。'''
    for text in ('普通文本', '[愉快]', '[疑问][引用 成员丁：[链接]]', '', None, '[OK]'):
        assert media.detect_media_kind(text) is None, text


def test_is_media_only():
    '''纯媒体判定：只有标记算纯媒体，带实义正文的不算。'''
    assert media.is_media_only('[图片]') is True
    assert media.is_media_only('[表情包]') is True
    assert media.is_media_only('[表情:嫌弃]') is True
    assert media.is_media_only('[视频]去玩') is False
    assert media.is_media_only('普通文本') is False
    assert media.is_media_only('[疑问][引用 成员丁：[链接]]') is False


def test_build_media_meta_has_no_bytes():
    '''§5.3.2：只记元数据，cache_path 一律 None，绝不带任何字节。'''
    meta = media.build_media_meta('[图片]', msg_type='image')
    assert meta['kind'] == 'image'
    assert meta['marker'] == '[图片]'
    assert meta['cache_path'] is None
    assert meta['bytes_stored'] is False
    assert meta['sha256'] is None and meta['md5'] is None and meta['size_bytes'] is None
    assert meta['decoded_status'] == 'not_decoded'
    assert '5.3.2' in meta['note']
    # 结构里不允许出现任何承载字节的键或值。
    assert not any(isinstance(v, (bytes, bytearray)) for v in meta.values())
    for bad in ('data', 'bytes', 'blob', 'payload', 'file_path'):
        assert bad not in meta
    # 必须能直接序列化进 media_meta_json。
    assert json.loads(json.dumps(meta, ensure_ascii=False))['kind'] == 'image'


def test_build_media_meta_non_media():
    '''非媒体也要返回完整结构（kind=None），方便统一写入列。'''
    meta = media.build_media_meta('普通文本', msg_type='text')
    assert meta['kind'] is None
    assert meta['cache_path'] is None
    assert meta['bytes_stored'] is False
    assert meta['msg_type'] == 'text'


# ---------------------------------------------------------------------------
# sender_safety
# ---------------------------------------------------------------------------
def _blocked_code(cfg, scope):
    try:
        sender_safety.assert_send_allowed(cfg, target_scope_type=scope)
    except sender_safety.SendBlocked as exc:
        return exc.code
    raise AssertionError('应当抛 SendBlocked: cfg=' + repr(cfg) + ' scope=' + repr(scope))


def test_send_blocked_is_runtime_error():
    '''SendBlocked 必须是 RuntimeError 子类且带稳定 code。'''
    err = sender_safety.SendBlocked(sender_safety.CODE_SHADOW_MODE, 'x')
    assert isinstance(err, RuntimeError)
    assert err.code == 'shadow_mode'
    assert err.as_dict()['code'] == 'shadow_mode'


def test_send_blocked_shadow_mode():
    '''影子模式为真 -> code=shadow_mode。'''
    cfg = {'bot': {'shadow_mode': True, 'send_enabled': True}}
    assert _blocked_code(cfg, 'account') == 'shadow_mode'


def test_send_blocked_send_disabled():
    '''影子模式关但 send_enabled 假 -> code=send_disabled。'''
    cfg = {'bot': {'shadow_mode': False, 'send_enabled': False}}
    assert _blocked_code(cfg, 'account') == 'send_disabled'


def test_send_blocked_group_forbidden():
    '''两个开关都放开也不许发群 -> code=group_send_forbidden。'''
    cfg = {'bot': {'shadow_mode': False, 'send_enabled': True}}
    assert _blocked_code(cfg, 'group') == 'group_send_forbidden'


def test_send_blocked_missing_config_fails_closed():
    '''配置缺失按最保守值处理：仍然拒绝（不许缺字段就放行）。'''
    assert _blocked_code({}, 'dm') == 'shadow_mode'
    assert _blocked_code(None, 'dm') == 'shadow_mode'


def test_send_blocked_unknown_scope():
    '''未知作用域类型直接拒绝（失败即关闭）。'''
    cfg = {'bot': {'shadow_mode': False, 'send_enabled': True}}
    assert _blocked_code(cfg, 'global') == 'unknown_scope_type'
    assert _blocked_code(cfg, '') == 'unknown_scope_type'


def test_send_blocked_no_implementation_at_all():
    '''即便前三条都放开，本仓库也没有发送实现 -> 仍然拒绝（send_not_implemented）。'''
    cfg = {'bot': {'shadow_mode': False, 'send_enabled': True}}
    assert _blocked_code(cfg, 'dm') == 'send_not_implemented'
    assert _blocked_code(cfg, 'account') == 'send_not_implemented'


def test_sender_safety_has_no_send_function():
    '''本模块不得存在任何以 send 开头的可调用实现（除了判定函数本身）。'''
    exported = [n for n in dir(sender_safety) if n.startswith('send')]
    assert exported == [], exported
    assert callable(sender_safety.assert_send_allowed)


def test_sender_safety_accepts_config_object():
    '''能读 core.config.Config 的点号取值接口（不绑死配置实现）。'''
    class FakeConfig:
        def __init__(self, values):
            self._v = values

        def flag(self, dotted, default=False):
            return bool(self._v.get(dotted, default))

    cfg = FakeConfig({'bot.shadow_mode': True, 'bot.send_enabled': True})
    assert _blocked_code(cfg, 'dm') == 'shadow_mode'


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith('test_') and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print('PASS ' + name)
        except Exception:
            failed += 1
            print('FAIL ' + name)
            traceback.print_exc()
    print('')
    print(str(len(tests) - failed) + ' passed, ' + str(failed) + ' failed')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
