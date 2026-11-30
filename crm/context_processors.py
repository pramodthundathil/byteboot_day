from crm.profit_sync import gym_crm_enabled


def gym_crm(request):
    return {'gym_crm_enabled': gym_crm_enabled(getattr(request, 'company', None))}
