p = r'C:\Users\h84085\Downloads\Implementazione distribution channel\Modelpoint\ITMO01.rpt'
r = open(p, 'rb').read().splitlines()
print('righe totali:', len(r))
for i in range(19368, len(r)):
    print(i + 1, r[i][:150])