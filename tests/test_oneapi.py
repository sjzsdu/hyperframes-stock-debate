"""AC-04/07/08/11: injected transport, no real credentials or network."""
import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from stocktalk.modules.providers import create_llm_client
from stocktalk.modules.providers.oneapi import BASE_URL, OneAPIClient, OneAPIRequestError, NoRedirect, validate_dialogue
from stocktalk.pipeline import Pipeline, load_config


class Response(io.BytesIO):
    pass


def response(data): return Response(json.dumps(data).encode())


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setenv('ONEAPI_API_KEY','fixture-only-not-a-real-key')
    monkeypatch.setattr('urllib.request.OpenerDirector.open',lambda *a,**k: pytest.fail('unexpected network'))


@pytest.mark.parametrize('flat',[False,True])
def test_factory_configuration_and_auth(flat):
    source={'provider':'oneapi','model':'fixture-model','options':{'base_url':BASE_URL,'api_key_env':'ONEAPI_API_KEY'}}
    client=create_llm_client(source if flat else {'dialogue':source})
    calls=[]
    def transport(req,timeout):
        calls.append(req)
        if req.get_method()=='GET':
            assert req.full_url==BASE_URL+'/models'
            return response({'data':[{'id':'fixture-model'}]})
        assert req.full_url==BASE_URL+'/chat/completions'
        assert req.get_header('Authorization')=='Bearer fixture-only-not-a-real-key'
        assert json.loads(req.data)['model']=='fixture-model'
        # socket 读超时有界即可；实际值随 SOCKET_READ_TIMEOUT，长剧本要覆盖生成静默期。
        assert timeout<=OneAPIClient.SOCKET_READ_TIMEOUT
        return response({'choices':[{'message':{'content':'ok'}}]})
    client._urlopen=transport
    assert client.chat('system','message')=='ok'
    assert len(calls)==2


def test_missing_key_stops_before_network(monkeypatch):
    monkeypatch.delenv('ONEAPI_API_KEY')
    with pytest.raises(OneAPIRequestError,match='CONFIG_MISSING'):
        OneAPIClient(urlopen=lambda *a,**k: pytest.fail('network')).models()


def test_long_dialogue_timeout_is_not_clamped_to_60s():
    # 2026-11-25 600185：长剧本生成实测 76s，旧代码把 300s 配置砍到 60s 必超时。
    client = OneAPIClient('fixture', default_timeout=300, validate_model=False)
    assert client.timeout == 300.0
    # 上限仍有界：超大值被钳到 MAX_TIMEOUT。
    assert OneAPIClient('fixture', default_timeout=9999).timeout == OneAPIClient.MAX_TIMEOUT


def test_socket_read_timeout_covers_long_generation_silence():
    # socket 读超时只管单次阻塞，必须大于网关生成期的静默时长（60s+）；
    # 5s socket 超时曾先于总预算误触发（600185 实锤）。
    seen = {}
    def transport(req, timeout):
        seen['socket'] = timeout
        return response({'choices':[{'message':{'content':'ok'}}]})
    client = OneAPIClient('fixture', default_timeout=300, urlopen=transport)
    client.chat('system', 'message', timeout=300)
    assert seen['socket'] == min(300.0, OneAPIClient.SOCKET_READ_TIMEOUT)
    assert seen['socket'] > 60


def test_models_get_retries_transient_blip_then_succeeds(monkeypatch):
    # 2026-12-01 22:39：/models 撞上一次 >5s 的瞬时抖动（正常端到端实测 0.18s），
    # 旧代码单次 5s 预算零重试 → 整轮运行裸 traceback。GET 幂等且结果已知，必须重试。
    monkeypatch.setattr(OneAPIClient, 'MODELS_BACKOFF', (0.0, 0.0))
    calls = []
    def transport(req, timeout):
        calls.append(timeout)
        if len(calls) < 3:
            raise TimeoutError('transient')
        return response({'data': [{'id': 'qwen-plus'}]})
    client = OneAPIClient('qwen-plus', urlopen=transport, validate_model=True)
    assert client.models() == ['qwen-plus']
    assert len(calls) == 3
    assert {t for t in calls} == {OneAPIClient.MODELS_TIMEOUT}


def test_models_get_gives_up_after_bounded_attempts(monkeypatch):
    monkeypatch.setattr(OneAPIClient, 'MODELS_BACKOFF', (0.0, 0.0))
    calls = []
    def transport(*a, **kw):
        calls.append(1)
        raise TimeoutError('gateway down')
    with pytest.raises(OneAPIRequestError) as error:
        OneAPIClient('fixture', urlopen=transport).models()
    assert error.value.code == 'UPSTREAM_TIMEOUT'
    # GET 无副作用：超时是「没发生」，不是「可能已发生」——重试与报错都不必含糊。
    assert error.value.outcome_unknown is False
    assert len(calls) == OneAPIClient.MODELS_ATTEMPTS


def test_models_get_never_retries_deterministic_auth_failure(monkeypatch):
    # 确定性失败（鉴权/配置/额度）重试只会白等——只放行瞬时类错误码。
    monkeypatch.setattr(OneAPIClient, 'MODELS_BACKOFF', (0.0, 0.0))
    calls = []
    def transport(req, **kw):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 401, 'secret upstream', {}, response({}))
    with pytest.raises(OneAPIRequestError, match='UPSTREAM_AUTH'):
        OneAPIClient(urlopen=transport).models()
    assert len(calls) == 1


@pytest.mark.parametrize('status,body,code',[(401,{},'UPSTREAM_AUTH'),(403,{},'UPSTREAM_AUTH'),(429,{},'RATE_LIMITED'),(429,{'error':{'code':'insufficient_quota'}},'QUOTA_EXCEEDED'),(404,{'error':{'code':'model_not_found'}},'MODEL_UNAVAILABLE'),(500,{'error':{'message':'fixture-only-not-a-real-key'}},'UPSTREAM_ERROR')])
def test_error_matrix_is_redacted(status,body,code):
    def transport(req,**kw): raise urllib.error.HTTPError(req.full_url,status,'secret upstream',{},response(body))
    with pytest.raises(OneAPIRequestError) as error: OneAPIClient(urlopen=transport).chat('s','m')
    assert error.value.code==code
    assert 'fixture-only' not in str(error.value)
    assert 'secret upstream' not in str(error.value)


@pytest.mark.parametrize('body',[b'bad json',b'{}',b'{"choices":[{"message":{"content":null}}]}'])
def test_invalid_success_body_does_not_leak_or_replay(body):
    calls=[]
    def transport(*a,**kw): calls.append(1); return Response(body)
    with pytest.raises(OneAPIRequestError): OneAPIClient(urlopen=transport).chat('s','m')
    assert len(calls)==1


def test_models_and_configuration_are_single_gateway():
    assert OneAPIClient(urlopen=lambda *a,**kw: response({'data':[{'id':'b'},{'id':'a'}]})).models()==['a','b']
    for options in ({'base_url':'https://other.invalid/v1'},{'base_url':'http://oneapi.wnbgj.com/v1'},{'api_key_env':'OTHER_KEY'}):
        with pytest.raises(OneAPIRequestError,match='CONFIG_INVALID'): OneAPIClient(**options)
    with pytest.raises(OneAPIRequestError): validate_dialogue({'dialogue':{'provider':'bailian-cli'}})
    with pytest.raises(OneAPIRequestError): NoRedirect().redirect_request(None,None,302,'',{},'https://other.invalid')


def test_post_read_timeout_propagates_through_normal_pipeline_only_once(tmp_path):
    config=load_config();config['output']['dir']=str(tmp_path)
    pipe=Pipeline(config,sleep=lambda _:pytest.fail('outer retry'))
    pipe.stock_client.get_stock_data=lambda _: {'code':'000001','quote':{'name':'平安银行','price':12}}
    calls=[]
    def transport(req,**kwargs): calls.append(req); raise TimeoutError('secret key should never escape')
    pipe.dialogue_gen._llm=OneAPIClient('fixture',urlopen=transport)
    with pytest.raises(OneAPIRequestError) as error: pipe.run('000001')
    assert error.value.code=='UPSTREAM_TIMEOUT'
    assert error.value.outcome_unknown is True
    assert len(calls)==1 and calls[0].get_method()=='POST'


def test_invalid_script_does_not_trigger_pipeline_replay(tmp_path):
    config=load_config();config['output']['dir']=str(tmp_path)
    pipe=Pipeline(config,sleep=lambda _:pytest.fail('outer retry'))
    pipe.stock_client.get_stock_data=lambda _: {'code':'000001','quote':{'name':'平安银行'}}
    calls=[]
    pipe.dialogue_gen._llm=OneAPIClient('fixture',urlopen=lambda *a,**kw: calls.append(1) or response({'choices':[{'message':{'content':'{}'}}]}))
    with pytest.raises(Exception):pipe.run('000001')
    assert len(calls)==1


def test_transport_supervisor_times_out_without_replaying_or_exposing_key(monkeypatch):
    import subprocess
    calls=[]
    def timeout(argv,**kwargs):
        calls.append((argv,kwargs))
        assert 'fixture-only' not in repr(argv)+kwargs['input']
        assert kwargs['timeout']<=OneAPIClient.MAX_TIMEOUT
        raise subprocess.TimeoutExpired(argv,kwargs['timeout'])
    monkeypatch.setattr('subprocess.run',timeout)
    with pytest.raises(OneAPIRequestError) as err:OneAPIClient('fixture').chat('s','m')
    assert err.value.outcome_unknown and len(calls)==1


def test_registered_provider_rejects_model_before_post():
    calls=[]
    client=create_llm_client({'dialogue':{'provider':'oneapi','model':'not-authorized'}})
    def transport(request,**kwargs):
        calls.append(request)
        return response({'data':[{'id':'allowed'}]})
    client._urlopen=transport
    with pytest.raises(OneAPIRequestError,match='MODEL_UNAVAILABLE'):client.chat('s','m')
    assert len(calls)==1 and calls[0].get_method()=='GET'


@pytest.mark.parametrize('override,expected', [(None, 300), (120, 120), (600, 600)])
def test_configured_timeout_reaches_supervised_transport(monkeypatch, override, expected):
    from stocktalk.modules.dialogue_generator import DialogueGenerator
    import subprocess
    config = load_config()
    config['dialogue'].update(provider='oneapi', model='fixture-model', timeout_seconds=300)
    client = DialogueGenerator(config)._llm
    client._model_ids = ['fixture-model']
    calls = []
    def run(argv, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
            {'data': {'choices': [{'message': {'content': 'ok'}}]}}))
    monkeypatch.setattr('subprocess.run', run)
    assert client.chat('s', 'm', timeout=override) == 'ok'
    assert calls[0]['timeout'] == expected
    assert json.loads(calls[0]['input'])['timeout'] == expected


@pytest.mark.parametrize('timeout', [0, -1, float('nan'), float('inf'), 'invalid'])
def test_invalid_timeout_is_explicit_configuration_error(timeout):
    with pytest.raises(OneAPIRequestError, match='CONFIG_INVALID'):
        OneAPIClient(default_timeout=timeout)
    with pytest.raises(OneAPIRequestError, match='CONFIG_INVALID'):
        OneAPIClient().chat('s', 'm', timeout=timeout)


@pytest.mark.parametrize('timeout', [True, False])
def test_boolean_timeout_is_rejected_at_provider_boundaries(timeout):
    with pytest.raises(OneAPIRequestError, match='CONFIG_INVALID'):
        OneAPIClient(default_timeout=timeout)
    with pytest.raises(OneAPIRequestError, match='CONFIG_INVALID'):
        OneAPIClient().chat('s', 'm', timeout=timeout)


@pytest.mark.parametrize('timeout', [True, False, 0, -1, None, 'invalid', float('nan'), float('inf')])
def test_dialogue_configuration_rejects_invalid_timeout_before_coercion(timeout):
    from stocktalk.modules.dialogue_generator import DialogueGenerator
    config = load_config()
    config['dialogue']['timeout_seconds'] = timeout
    with pytest.raises(OneAPIRequestError, match='CONFIG_INVALID'):
        DialogueGenerator(config)
