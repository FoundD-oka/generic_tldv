import importlib.util
import json
from pathlib import Path
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

spec = importlib.util.spec_from_file_location('kabosu_bridge', Path(__file__).with_name('kabosu_minutes_bridge.py'))
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def request():
    return {'meeting_id':81,'final_run_id':'run-1','title':'案件定例','transcript':'先頭\n全ての発言\n最後の決定'}


def wait_job(jobs, key):
    for _ in range(100):
        job=jobs.get(key)
        if job['status'] not in {'queued','running'}:return job
        time.sleep(.01)
    raise AssertionError('job did not finish')


def test_duplicate_submissions_run_kabosu_once_and_survive_restart(tmp_path):
    calls=[]
    release=threading.Event()
    def run(data, directory):
        calls.append(data)
        release.wait(2)
        return {'markdown':'検品済み'}
    jobs=bridge.Jobs(tmp_path,runner=run)
    first=jobs.submit(request())
    second=jobs.submit(request())
    assert first['id']==second['id']
    release.set()
    assert wait_job(jobs,first['id'])['status']=='succeeded'
    restarted=bridge.Jobs(tmp_path,runner=lambda *a:pytest.fail('must not regenerate'))
    assert restarted.submit(request())['result']['markdown']=='検品済み'
    assert calls==[request()]


def test_interrupted_run_requires_reconciliation_without_blind_retry(tmp_path):
    key=bridge.job_key(request())
    directory=tmp_path/key;directory.mkdir()
    bridge.save_json(directory/'job.json',{'id':key,'status':'running'})
    jobs=bridge.Jobs(tmp_path,runner=lambda *a:pytest.fail('must not regenerate'))
    assert jobs.submit(request())['status']=='unknown'


def test_failed_kabosu_never_falls_back_or_reinvokes(tmp_path):
    calls=[]
    def fail(*args):
        calls.append(1)
        raise ValueError('secret text must not be exposed')
    jobs=bridge.Jobs(tmp_path,runner=fail)
    first=jobs.submit(request())
    assert wait_job(jobs,first['id'])['error']=='kabosu_generation_or_review_failed'
    assert jobs.submit(request())['status']=='failed'
    assert calls==[1]
    assert 'secret text' not in (tmp_path/first['id']/'job.json').read_text()


def test_http_authentication_and_full_transcript_round_trip(tmp_path):
    calls=[]
    def run(data, directory):
        calls.append(data)
        return {'markdown':'議事録'}
    jobs=bridge.Jobs(tmp_path,runner=run)
    server=ThreadingHTTPServer(('127.0.0.1',0),bridge.handler(jobs,'secret'))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        url=f'http://127.0.0.1:{server.server_port}'
        with httpx.Client() as client:
            assert client.post(url+'/jobs',json=request()).status_code==401
            assert calls==[]
            headers={'Authorization':'Bearer secret'}
            r=client.post(url+'/jobs',json=request(),headers=headers)
            assert r.status_code in (200,202)
            key=r.json()['id'];wait_job(jobs,key)
            assert client.get(url+'/jobs/'+key).status_code==401
            assert client.get(url+'/jobs/'+key,headers=headers).json()['status']=='succeeded'
            assert calls==[request()]
            assert client.post(url+'/jobs',json={**request(),'final_run_id':'../escape'},headers=headers).status_code==400
    finally:
        server.shutdown();server.server_close()


def artifacts(tmp_path):
    transcript=tmp_path/'transcript.md';transcript.write_text('全文')
    directory=tmp_path/'artifacts';directory.mkdir()
    minutes=directory/'minutes.md';minutes.write_text('# 検品済み')
    structured=directory/'structured.json';structured.write_text('{}')
    generation=directory/'generation.json'
    bridge.save_json(generation,{'mode':'structured','runId':'kabosu-run','transcriptHash':bridge.digest(transcript.read_bytes())})
    review=directory/'review.json'
    bridge.save_json(review,{'status':'passed','minutes_sha256':bridge.digest(minutes.read_bytes()),'structured_sha256':bridge.digest(structured.read_bytes()),'checks':['原文の決定・担当・期限・未完了作業を照合']})
    manifest={'status':'succeeded','channel_id':'123','transcript_sha256':bridge.digest(transcript.read_bytes()),'minutes_path':str(minutes),'structured_path':str(structured),'generation_path':str(generation),'review_path':str(review)}
    return manifest,transcript,directory


def test_review_and_existing_kabosu_verifiers_are_required(tmp_path):
    manifest,transcript,directory=artifacts(tmp_path)
    with patch.object(bridge.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as run:
        result=bridge.verify_result(manifest,transcript,'123',directory)
    assert result['generator']=='kabosu' and result['reviewed']
    assert len(run.call_args_list)==2
    assert any('kabosu-minutes-render-cli.mjs' in str(c.args[0]) for c in run.call_args_list)
    pair=[c.args[0] for c in run.call_args_list if 'verify-minutes-pair.py' in str(c.args[0])]
    assert len(pair)==1
    # Evidence line IDs cited by the minutes must exist in the transcript Kabosu was given.
    assert pair[0][pair[0].index('--transcript')+1]==str(transcript)


def test_result_tells_whether_the_action_cards_were_made(tmp_path):
    manifest,transcript,directory=artifacts(tmp_path)
    with patch.object(bridge.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
        assert bridge.verify_result(manifest,transcript,'123',directory)['action_cards'] is False
        structured=Path(manifest['structured_path']);structured.write_text('{"action_cards":{}}')
        review=Path(manifest['review_path'])
        bridge.save_json(review,{**json.loads(review.read_text()),'structured_sha256':bridge.digest(structured.read_bytes())})
        assert bridge.verify_result(manifest,transcript,'123',directory)['action_cards'] is True


def test_kabosu_is_asked_to_make_the_cards_before_the_final_review(tmp_path):
    sent=[]
    async def channel(data):return {'channel_id':'123','fallback_reason':None}
    def run(command,**kwargs):
        sent.append(command[-1]);return SimpleNamespace(returncode=1)
    with patch.object(bridge,'resolve_channel',channel),patch.object(bridge.subprocess,'run',run),pytest.raises(ValueError):
        bridge.run_kabosu(request(),tmp_path)
    assert sent[0].index('アクションカードに置き換える')<sent[0].index('integration-review.json')


@pytest.mark.parametrize('invalid',['body_changed','wrong_source','wrong_channel','outside_path','no_review','verifier_failed'])
def test_invalid_or_unreviewed_artifacts_are_rejected(tmp_path,invalid):
    manifest,transcript,directory=artifacts(tmp_path)
    if invalid=='body_changed':Path(manifest['minutes_path']).write_text('未検品に変更')
    if invalid=='wrong_source':manifest['transcript_sha256']='wrong'
    if invalid=='wrong_channel':manifest['channel_id']='999'
    if invalid=='outside_path':manifest['minutes_path']=str(transcript)
    if invalid=='no_review':bridge.save_json(Path(manifest['review_path']),{'status':'pending'})
    with patch.object(bridge.subprocess,'run',return_value=SimpleNamespace(returncode=1 if invalid=='verifier_failed' else 0)):
        with pytest.raises(ValueError):bridge.verify_result(manifest,transcript,'123',directory)
