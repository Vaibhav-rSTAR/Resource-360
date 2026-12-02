from app.services.excel_import import parse_workbook

def test_supplied_workbook_migration_preview():
    result=parse_workbook('/mnt/data/ResourceHeatMap-Project(1).xlsx')
    assert result['summary']['records']==189
    assert result['summary']['unique_clients']==18
    assert result['summary']['unique_projects']==35
    assert result['summary']['unique_employee_names']==107
    assert result['week_start_dates'][0]=='2026-01-05'
    assert result['week_start_dates'][-1]=='2027-12-27'
    assert result['summary']['issues']>0
    assert any(x['field']=='contractual_allocation_pct' for x in result['issues'])
