import pytest
from app.services.calculations import calculate_weekly_capacity

@pytest.mark.parametrize('hours,pct,available,over',[( [(40,'Billable')],100,0,0), ([(20,'Billable'),(20,'Non-Billable')],100,0,0), ([(20,'Billable'),(12,'Billable'),(4,'Non-Billable')],90,4,0), ([(40,'Billable'),(8,'Billable')],120,0,8), ([],0,40,0)])
def test_planned_capacity(hours,pct,available,over):
    result=calculate_weekly_capacity(hours,[],40)
    assert result.planned_pct==pct
    assert result.available_hours==available
    assert result.over_allocation_hours==over

def test_commitment_is_not_an_input_to_planned_calculation():
    # Contractual commitment is persisted separately; 50% commitment does not cap a 40h plan.
    result=calculate_weekly_capacity([(40,'Billable')],[],40)
    assert result.planned_pct==100

def test_actual_is_independent():
    result=calculate_weekly_capacity([(40,'Billable')],[(32,'Billable')],40)
    assert result.planned_pct==100 and result.actual_pct==80

def test_invalid_capacity():
    with pytest.raises(ValueError): calculate_weekly_capacity([],[],0)
