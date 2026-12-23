import base64
import json
import os
from urllib.error import HTTPError

import pytest
from playwright.sync_api import expect, sync_playwright

from attachments import AttachmentError, MAX_TOTAL_BYTES, StagedAttachments, decode_attachments
from engine import cli_stdin
from offline_lab import Lab

# Valid 20 × 20 RGB PNG. New Claude Code builds validate images before sending.
PNG = 'iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAIAAAAC64paAAAAGklEQVR4nGNQmPCBbMQwqnlU86jmUc0DqxkA7mmKHxL7bywAAAAASUVORK5CYII='
PDF = base64.b64encode(b'%PDF-1.4\n% offline test fixture\n%%EOF\n').decode('ascii')
TEXT = base64.b64encode(b'NATIVE-ONLY-ATTACH-FIXTURE').decode('ascii')


def test_structured_stdin_and_attachment_cleanup(tmp_path):
    records = decode_attachments([{'name': '图片.png', 'data': PNG}, {'name': 'a.pdf', 'data': PDF},
                                  {'name': '一 二.note', 'data': TEXT}])
    staged = StagedAttachments(tmp_path, records)
    try:
        wire = json.loads(cli_stdin('  正文\n', blocks=staged.blocks))['message']['content']
        assert wire[0] == {'type': 'text', 'text': '  正文\n'}
        assert [wire[1]['type'], wire[2]['type']] == ['image', 'document']
        assert wire[3]['text'] == '@"' + (staged.folder / '3' / '一 二.note').as_posix() + '"'
        assert (staged.folder / '3' / '一 二.note').read_bytes() == base64.b64decode(TEXT)
    finally:
        staged.close()
    assert not staged.folder.exists()


@pytest.mark.parametrize('name', ['../secrets.txt', 'COM1.txt', 'CONOUT$.txt', 'drive:stream', ' x. ', 'bad\u202e.png', 'bad\ud800.png'])
def test_invalid_attachment_names(name):
    with pytest.raises(AttachmentError):
        decode_attachments([{'name': name, 'data': TEXT}])


def test_attachment_size_and_encoding_rejected():
    with pytest.raises(AttachmentError, match='编码'):
        decode_attachments([{'name': 'x', 'data': 'data:not-base64'}])
    mb = base64.b64encode(b'x' * (1024 * 1024)).decode('ascii')
    assert len(decode_attachments([{'name': 'x', 'data': mb}] * 6)) == 6
    huge = base64.b64encode(b'x' * (MAX_TOTAL_BYTES // 2 + 1)).decode('ascii')
    with pytest.raises(AttachmentError, match='合计'):
        decode_attachments([{'name': 'x', 'data': huge}] * 2)


def test_true_cli_receives_image_document_and_native_file_reference(tmp_path):
    lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
    try:
        path = f'chats/{lab.api("chats", "POST", {})["id"]}'
        prompt = '  ATTACH_WIRE_QA\n'
        files = [{'name': 'image.png', 'data': PNG}, {'name': 'a.pdf', 'data': PDF},
                 {'name': '一 二.txt', 'data': TEXT}]
        with pytest.raises(HTTPError) as error:
            lab.api(path + '/turn', 'POST', {'text': ' ', 'files': files})
        assert error.value.code == 400 and not lab.mock.calls
        run = lab.api(path + '/turn', 'POST', {'text': prompt, 'files': files})['run']
        assert lab.finish(run)[0]['state'] == 'done'
        wire = lab.mock.calls[-1]
        assert wire['attachment_types'] == ['image/png', 'application/pdf']
        assert wire['attachment_text_exact'] and wire['attachment_native_read'] and not wire['attachment_app_instruction']
        row = lab.api(path)['messages'][0]
        assert row['text'] == prompt and row['files'] == [f['name'] for f in files]
        assert not list(lab.data.glob('turn-files-*'))
    finally:
        lab.close()


def test_composer_drops_file_pastes_image_and_does_not_consume_text(tmp_path):
    lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge' if os.name == 'nt' else 'chromium', headless=True,
                                         args=['--disable-background-networking', '--no-first-run'])
            page = browser.new_page()
            page.goto(lab.origin + '/#key=' + lab.key)
            box = page.get_by_role('textbox', name='消息', exact=True)
            expect(box).to_be_enabled()
            assert box.evaluate('''el => {
              const t = new DataTransfer(); t.setData('text/plain', 'ordinary text');
              return el.dispatchEvent(new DragEvent('dragover', {dataTransfer: t, bubbles: true, cancelable: true}));
            }''')
            assert not page.locator('.composer').evaluate("el => el.classList.contains('drag')")
            box.evaluate('''el => {
              const t = new DataTransfer(); t.items.add(new File(['ordinary fixture'], 'drop file.bin'));
              el.dispatchEvent(new DragEvent('drop', {dataTransfer: t, bubbles: true, cancelable: true}));
            }''')
            expect(page.get_by_role('button', name='移除 drop file.bin', exact=True)).to_be_visible()
            box.evaluate('''(el, b64) => {
              const t = new DataTransfer();
              t.items.add(new File([Uint8Array.from(atob(b64), c => c.charCodeAt(0))], 'pasted.png', {type: 'image/png'}));
              el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: t, bubbles: true, cancelable: true}));
            }''', PNG)
            expect(page.get_by_role('button', name='移除 pasted.png', exact=True)).to_be_visible()
            assert not lab.mock.calls
            assert 'pasted.png' not in page.evaluate('sessionStorage.getItem("inkharbor-drafts")')
            assert box.evaluate('''el => {
              const t = new DataTransfer(); t.setData('text/plain', 'verbatim');
              return el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: t, bubbles: true, cancelable: true}));
            }''')  # normal text paste is not cancelled
            page.get_by_role('button', name='移除 drop file.bin', exact=True).click()
            expect(page.get_by_role('button', name='移除 drop file.bin', exact=True)).to_have_count(0)
            browser.close()
    finally:
        lab.close()
