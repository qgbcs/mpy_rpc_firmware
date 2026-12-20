import bluetooth
import gc
import time

gc.collect()
b = bluetooth.BLE()
b.active(True)
found = []


def irq(event, data):
    if event == 5:
        found.append((data[3], bytes(data[4])))


b.irq(irq)
b.gap_scan(6000, 30000, 30000, True)
time.sleep(6)
try:
    b.gap_scan(None)
except Exception as e:
    print("stop-error", e)
print("count", len(found))
for rssi, adv in found[:20]:
    print("adv", rssi, adv.hex())
print("mem", gc.mem_free())
