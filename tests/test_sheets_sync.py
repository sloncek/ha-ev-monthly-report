import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from custom_components.energy_ledger.sheets_sync import FIELDS, GoogleSheetsWriter, SheetsSyncError, plan_sync, spreadsheet_id
from custom_components.energy_ledger.sheets_controller import SheetsController


def cell(value):
    if value is None:return {}
    key='boolValue' if isinstance(value,bool) else 'numberValue' if isinstance(value,(int,float)) else 'stringValue'
    return {'userEnteredValue':{key:value},'effectiveValue':{key:value}}


def grid():return [[cell(f) for f in FIELDS]]


def apply(rows, plan):
    import re
    result=deepcopy(rows)
    for update in plan.updates:
        match=re.search(r'!([A-Z]+)(\d+)',update['range']);col=0
        for c in match[1]:col=col*26+ord(c)-64
        row=int(match[2])-1
        while len(result)<=row:result.append([])
        for offset,value in enumerate(update['values'][0]):
            while len(result[row])<col+offset:result[row].append({})
            result[row][col-1+offset]=cell(value)
    return result


def test_add_update_and_identical_second_run_without_writes():
    months=[{'month':'2025-02','status':'REPORTED','home_kwh':'123.456','reported_eur':'10.50'},
            {'month':'2025-01','status':'DRAFT','home_kwh':'0.000','energy_complete':False}]
    first=plan_sync(months,grid(),'Data')
    assert (first.added,first.updated,first.unchanged)==(2,0,0)
    rows=apply(grid(),first)
    second=plan_sync(months,rows,'Data')
    assert second.updates==[] and second.unchanged==2
    changed=deepcopy(months);changed[0]['home_kwh']='124.456'
    third=plan_sync(changed,rows,'Data')
    assert (third.added,third.updated,third.unchanged)==(0,1,1)
    assert len(third.updates)==1
    assert third.updates[0]=={'range':"'Data'!E3",'values':[[124.456]]}


def test_empty_tab_initializes_headers_and_preserves_null_as_blank():
    plan=plan_sync([{'month':'2025-01','odometer_km':None,'home_kwh':'0.000'}],[],"Owner's data")
    assert plan.updates[0]['range']=="'Owner''s data'!A1:U1"
    assert all(update['range']!="'Owner''s data'!C2" for update in plan.updates)
    assert any(update['values']==[[0.0]] for update in plan.updates)


def test_only_managed_changed_cells_are_written_and_formulas_are_preserved():
    rows=apply(grid(),plan_sync([{'month':'2025-01','home_kwh':1}],grid(),'Data'))
    rows[0].append(cell('Manual note'));rows[1].extend([{}]*(len(FIELDS)-len(rows[1])));rows[1].append(cell('Keep me'))
    rows[1][4]={'userEnteredValue':{'formulaValue':'=1'},'effectiveValue':{'numberValue':1}}
    assert plan_sync([{'month':'2025-01','home_kwh':'1.000'}],rows,'Data').updates==[]
    with pytest.raises(SheetsSyncError,match='formula_in_managed_cell'):
        plan_sync([{'month':'2025-01','home_kwh':2}],rows,'Data')
    plan=plan_sync([{'month':'2025-01','reported_eur':'2.00'}],rows,'Data')
    assert [x['range'] for x in plan.updates]==["'Data'!N2"]
    assert rows[1][-1]==cell('Keep me')


def test_missing_source_values_do_not_erase_existing_values():
    rows=apply(grid(),plan_sync([{'month':'2025-01','odometer_km':12345.6}],grid(),'Data'))
    assert plan_sync([{'month':'2025-01','odometer_km':None}],rows,'Data').updates==[]


@pytest.mark.parametrize('bad',[float('nan'),float('inf'),'1e1000000',{},True])
def test_invalid_numbers_are_rejected_before_writing(bad):
    with pytest.raises(SheetsSyncError):plan_sync([{'month':'2025-01','home_kwh':bad}],grid(),'Data')


def test_duplicate_months_and_bad_headers_fail_without_arbitrary_row_choice():
    with pytest.raises(SheetsSyncError,match='duplicate_source_month'):
        plan_sync([{'month':'2025-01'},{'month':'2025-01'}],grid(),'Data')
    rows=grid()+[[cell('2025-01')],[cell('2025-01')]]
    with pytest.raises(SheetsSyncError,match='duplicate_destination_month'):
        plan_sync([{'month':'2025-01'}],rows,'Data')
    with pytest.raises(SheetsSyncError,match='missing_or_duplicate_headers'):
        plan_sync([{'month':'2025-01'}],[[cell('Existing unrelated report')]],'Data')


def test_append_skips_rows_with_manual_content_even_if_month_is_blank():
    rows=grid()+[[{},cell('Keep this row')]]
    plan=plan_sync([{'month':'2025-01'}],rows,'Data')
    assert plan.updates==[{'range':"'Data'!A3",'values':[['2025-01']]}]


def test_comparison_does_not_confuse_boolean_false_with_numeric_zero():
    rows=grid()+[[cell('2025-01')]+[{}]*15+[cell(0)]]
    plan=plan_sync([{'month':'2025-01','pending_delta_verified':False}],rows,'Data')
    assert plan.updates==[{'range':"'Data'!Q2",'values':[[False]]}]


def test_spreadsheet_id_does_not_allow_arbitrary_service_urls():
    assert spreadsheet_id('https://docs.google.com/spreadsheets/d/'+'a'*25+'/edit')=='a'*25
    with pytest.raises(SheetsSyncError):spreadsheet_id('https://evil.example/token')


class FakeGoogle:
    def __init__(self):self.rows=grid();self.writes=[]
    def request(self,method,url,**kwargs):
        if method=='GET' and kwargs.get('params',{}).get('fields')=='sheets.properties':
            body={'sheets':[{'properties':{'title':'Data','sheetId':1,'gridProperties':{'rowCount':200,'columnCount':22}}}]}
        elif method=='GET':body={'sheets':[{'properties':{'sheetId':99}}, {'properties':{'sheetId':1},'data':[{'rowData':[{'values':r} for r in self.rows]}]}]}
        else:
            self.writes.append(kwargs['json']);assert kwargs['json']['valueInputOption']=='RAW'
            self.rows=apply(self.rows,SimpleNamespace(updates=kwargs['json']['data']));body={}
        return SimpleNamespace(status_code=200,json=lambda:body)
    def close(self):pass


def test_google_adapter_adds_changes_and_skips_identical_rows_end_to_end():
    writer=GoogleSheetsWriter('/unused/private.json','a'*25,'Data');google=FakeGoogle();writer.session=google
    source=[{'month':'2025-01','home_kwh':'10.500','status':'DRAFT'}]
    assert writer.sync(source)=={'added':1,'updated':0,'unchanged':0}
    assert writer.sync(source)=={'added':0,'updated':0,'unchanged':1}
    assert len(google.writes)==1
    source[0]['home_kwh']='11.500'
    assert writer.sync(source)=={'added':0,'updated':1,'unchanged':0}
    assert len(google.writes)==2
    assert google.rows[1][4]['effectiveValue']=={'numberValue':11.5}


def test_api_disabled_is_visible_without_leaking_google_response():
    writer=GoogleSheetsWriter('/unused/private.json','a'*25,'Data')
    writer.session=SimpleNamespace(request=lambda *a,**k:SimpleNamespace(status_code=403,json=lambda:{'error':{'message':'PRIVATE DATA','details':[{'reason':'SERVICE_DISABLED'}]}}))
    with pytest.raises(SheetsSyncError,match='^google_sheets_api_disabled$'):writer.sync([])


def test_ha_controller_reports_success_and_sanitizes_errors():
    listeners=[]
    async def executor(func,*args):return func(*args)
    async def history(*args):return {'months':[{'month':'2025-01'}]}
    coordinator=SimpleNamespace(config={'google_sheets_enabled':True},request=history,async_update_listeners=lambda:listeners.append(True))
    controller=SheetsController(SimpleNamespace(async_add_executor_job=executor),coordinator)
    controller.writer=SimpleNamespace(sync=lambda rows:{'added':1,'updated':0,'unchanged':0},close=lambda:None)
    result=asyncio.run(controller.sync());assert result['state']=='success' and result['added']==1
    assert result['last_success']
    def fail(rows):raise RuntimeError('PRIVATE KEY OR TOKEN')
    controller.writer.sync=fail
    result=asyncio.run(controller.sync());assert result['error']=='google_sync_failed'
    assert 'PRIVATE' not in str(result)
    assert len(listeners)==2


def test_disabled_controller_does_not_read_credentials_or_call_google():
    controller=SheetsController(SimpleNamespace(),SimpleNamespace(config={}))
    assert asyncio.run(controller.sync())['state']=='disabled'
    assert controller.writer is None


def test_ha_scheduler_runs_once_and_throttles_even_when_called_repeatedly():
    async def run():
        tasks=[]
        async def executor(func,*args):return func(*args)
        async def history(*args):return {'months':[]}
        def background(coro,name):
            task=asyncio.create_task(coro);tasks.append(task);return task
        coordinator=SimpleNamespace(config={'google_sheets_enabled':True},request=history,async_update_listeners=lambda:None)
        controller=SheetsController(SimpleNamespace(async_add_executor_job=executor,async_create_background_task=background),coordinator)
        controller.writer=SimpleNamespace(sync=lambda rows:{'added':0,'updated':0,'unchanged':0},close=lambda:None)
        controller.schedule();controller.schedule();await tasks[0];controller.schedule()
        assert len(tasks)==1
        await controller.stop();controller.schedule();assert len(tasks)==1
    asyncio.run(run())
