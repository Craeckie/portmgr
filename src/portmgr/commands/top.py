from portmgr import command_list, runCompose

def func(action):
    relative = action['relative']

    res = runCompose(["top"])

    if res != 0:
        print("Error listing processes of containers in " + relative + "!\n")

    return res


command_list['t'] = {
    'hlp': 'List processes in containers',
    'ord': 'nrm',
    'fnc': func,
    'parallel': True
}
