import hashlib
from unittest.mock import AsyncMock,patch
import httpx
import pytest
from meeting_api import meeting_minutes,drive_export
from .test_final_meeting_package import ready_meeting,export_db,kabosu_result


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid',['provider','unreviewed','wrong_source','empty','missing_generation','missing_review'])
async def test_only_verified_kabosu_results_are_accepted(monkeypatch,invalid):
    monkeypatch.setenv('KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET','secret')
    result={**kabosu_result(),'transcript_sha256':hashlib.sha256('全文'.encode()).hexdigest()}
    if invalid=='provider':result['generator']='groq'
    if invalid=='unreviewed':result['reviewed']=False
    if invalid=='wrong_source':result['transcript_sha256']='wrong'
    if invalid=='empty':result['markdown']=''
    if invalid=='missing_generation':result.pop('generation_id')
    if invalid=='missing_review':result.pop('review_sha256')
    client=AsyncMock();client.__aenter__.return_value=client
    client.post.return_value=httpx.Response(200,json={'id':'a'*64,'status':'succeeded','result':result})
    with patch.object(meeting_minutes.httpx,'AsyncClient',return_value=client):
        with pytest.raises(meeting_minutes.MinutesGenerationError) as exc:
            await meeting_minutes.generate_meeting_minutes('定例','全文',meeting_id=81,final_run_id='run-1')
    assert exc.value.retryable is False
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_pending_kabosu_job_is_polled_without_resubmitting(monkeypatch):
    monkeypatch.setenv('KABOSU_DRIVE_EXPORT_WEBHOOK_SECRET','secret')
    result={**kabosu_result(),'transcript_sha256':hashlib.sha256('全文'.encode()).hexdigest()}
    client=AsyncMock();client.__aenter__.return_value=client
    client.post.return_value=httpx.Response(202,json={'id':'a'*64,'status':'running'})
    client.get.return_value=httpx.Response(200,json={'id':'a'*64,'status':'succeeded','result':result})
    with patch.object(meeting_minutes.httpx,'AsyncClient',return_value=client),patch.object(meeting_minutes.asyncio,'sleep',new=AsyncMock()):
        returned=await meeting_minutes.generate_meeting_minutes('定例','全文',meeting_id=81,final_run_id='run-1')
    assert returned['generator']=='kabosu'
    client.post.assert_awaited_once();client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_original_generator_cache_is_not_reused(monkeypatch):
    monkeypatch.setenv('KABOSU_POST_MEETING_PACKAGE_ENABLED','true')
    monkeypatch.setenv('KABOSU_DRIVE_SHARE_DOMAIN','')
    meeting=ready_meeting()
    db=export_db(meeting)
    row=db.execute.side_effect
    # Even a matching source hash cannot make old independently generated minutes eligible.
    meeting.data['drive_export']['minutes']={'source_sha256':'same','markdown':'旧独自議事録','file_id':'old-minutes'}
    with patch.object(drive_export,'build_drive_markdown',return_value='全文'), \
         patch.object(drive_export.hashlib,'sha256') as sha, \
         patch.object(drive_export,'generate_meeting_minutes',new=AsyncMock(return_value=kabosu_result('カボス議事録'))) as generate, \
         patch.object(drive_export,'upload_markdown_to_drive',new=AsyncMock(return_value={'id':'file','webViewLink':'https://drive/file'})), \
         patch.object(drive_export,'send_drive_export_completed_hook',new=AsyncMock()), \
         patch.object(drive_export.attributes,'flag_modified'):
        sha.return_value.hexdigest.return_value='same'
        await drive_export.run_drive_export(meeting.id,db)
    generate.assert_awaited_once_with('案件定例','全文',meeting_id=meeting.id,final_run_id='run-1')
    assert meeting.data['drive_export']['minutes']['generator']=='kabosu'
    assert meeting.data['drive_export']['minutes']['markdown']=='カボス議事録'
