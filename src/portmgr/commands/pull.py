from portmgr import command_list, runCompose


def func(action):
    relative = action['relative']

    res = runCompose(["pull"])

    if res != 0:
        print("Error pulling " + relative + "!")

    return res

command_list['p'] = {
    'hlp': 'Pull image from repository',
    'ord': 'nrm',
    'fnc': func,
    'parallel': True
}
