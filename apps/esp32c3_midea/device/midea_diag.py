# -*- coding: utf-8 -*-
"""临时诊断：看关掉 WiFi 前后 IDF 堆的最大连续块，再试 BLE 初始化。"""
import gc
import time


def heaps(tag):
    try:
        import esp32
        print(tag, esp32.idf_heap_info(0), gc.mem_free())
    except Exception as error:
        print(tag, "heap err", error)


def go():
    heaps("wifi_on ")
    try:
        import network
        w = network.WLAN(network.STA_IF)
        w.active(False)
    except Exception as error:
        print("wlan off err", error)
    time.sleep(1)
    gc.collect()
    heaps("wifi_off")
    try:
        import bluetooth
        b = bluetooth.BLE()
        print("before_active")
        b.active(True)
        print("ble_ok")
        heaps("ble_on  ")
    except Exception as error:
        print("ble err", error)
    time.sleep(2)
    try:
        import machine
        machine.reset()
    except Exception:
        pass
