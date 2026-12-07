"""最小上位机示例。

温度语义（E-065）：温控节点固件已完成 255℃ 回绕补偿，`get_current_temp()`
返回的 `left` / `right` 恒为**真实摄氏度**，本工程不再持有 `temp_raw`、
温度来源标记、NTC 换算或饱和保持逻辑，只负责接收 / 显示 / 保存。
"""
from cooktop_wifi import CooktopReader, protocol as P

reader = CooktopReader()                 # 构造即开始监听 0.0.0.0:8888
print(reader.get_status()["listen"])     # → 0.0.0.0:8888

ok=reader.get_status()["connected"]      #bool,ok=True 连接成功

temp = reader.get_current_temp()["left"]         # 获取温度（设备已补偿的真实摄氏度）
print("%.1f" % temp)

res = reader.set_level(P.LEVEL_HIGH)     # 调大火
print(res.ok, res.text)                  # → True 大火

res = reader.set_level(P.LEVEL_MID)      # 调中火
print(res.ok, res.text)                  # → True 中火

res = reader.set_level(P.LEVEL_LOW)      # 调小火
print(res.ok, res.text)                  # → True 小火

reader.flame_off("left")                 #关左灶
reader.flame_off("right")                #关右灶
reader.flame_off("both")                 #关左右灶


reader.close()                           # 退出时一定调