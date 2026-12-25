from portmgr import command_list, runCompose

def func(action):
    relative = action['relative']

    res = runCompose(["stop"])
    # p = subprocess.Popen(["docker-compose", "stop"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

     #out, err = p.communicate()

     #if out != "":
     #    print(out.decode("UTF-8"))

    if res != 0:
        print("Error stopping " + relative + "!")
    
    # print(bcolors.FAIL + err.decode("UTF-8") + bcolors.ENDC)

    return res

command_list['s'] = {
    'hlp': 'Stop container',
    'ord': 'rev',
    'fnc': func,
    'parallel': True
}
