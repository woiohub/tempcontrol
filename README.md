tempcontrol:.
├─docs #项目文档
├─firmware #ESP32-S3-CAM
│  ├─components 
│  │  ├─app_config #nvs数据持久化
│  │  │  └─include
│  │  ├─app_state #系统日志
│  │  │  └─include
│  │  ├─ble_prov #蓝牙
│  │  │  └─include
│  │  ├─camera_hal #硬件抽象和模块数据结构
│  │  │  └─include
│  │  ├─ctrl_srv #控制信息
│  │  │  └─include
│  │  ├─net_conn #无线
│  │  │  └─include
│  │  ├─proto #协议，负责数据编解码，打包
│  │  │  └─include
│  │  ├─video_srv #视频数据上行
│  │  │  └─include
│  │  └─wifi_mgr #WIFI
│  │      └─include
│  ├─docs
│  └─main #主程序入口
├─firmware_heater #ESP32
│  ├─components
│  │  ├─app_config #nvs数据持久化
│  │  │  └─include
│  │  ├─app_state #系统日志
│  │  │  └─include
│  │  ├─ble_prov #蓝牙
│  │  │  └─include
│  │  ├─ctrl_srv #控制信息接收发送
│  │  │  └─include
│  │  ├─heater #灶台温控驱动
│  │  │  └─include
│  │  ├─net_conn #网络层
│  │  │  └─include
│  │  ├─proto #协议，负责数据编解码，打包
│  │  │  └─include
│  │  └─wifi_mgr #WIFI
│  │      └─include
│  ├─docs
│  └─main #主程序入口
├─host #上位机
│  ├─app
│  │  ├─core #应用层
│  │  └─ui #可视化UI
│  │      └─qml
│  │          └─components
│  ├─docs
│  └─tests #模块测试脚本
└─SensorMaterial #灶台温控设备一帧数据组成

# firmware：基于ESP32-S3-CAM连接摄像头模块

编译与烧录
```IDF_v5.3.5_Powershell
cd /tempcontrol/firmware
idf.py set-target esp32s3
idf.py build
#将x换成具体的串口号，通过设备管理器查看
idf.py -p COMx flash 
idf.py -p COMx monitor

# firmware_heater:基于ESP32连接灶台温控
idf.py set-target esp32
idf.py build
#将x换成具体的串口号，通过设备管理器查看
idf.py -p COMx flash 
idf.py -p COMx monitor

# host：基于python的上位机
cd host
python -m venv tempcontrol #创建虚拟环境
source tempcontrol/Scripts/activate  #激活虚拟环境（每次启动上位机时要先激活环境）
pip install -r requirements.txt #安装环境所需的依赖（安装一次即可）
python main.py #运行

# 设备接线：
灶台温控->ESP32：
红->3.3V
橙->TX2
黄->RX2
绿->GND

#利用上位机对设备进行配网：

-提示：当开发板未配置正确的WIFI名和密码或者要连接的PC端的IP地址错误连接不上，板载常亮的蓝色LED会开始连续闪烁，此时表明开发板进入蓝牙配网模式

-蓝牙配网步骤：
扫描设备连接到设备后填写以下内容:
SSID：WiFi名
密码：WiFi密码
上位机IP:打开终端并输入ipconfig命令，找到网络适配器WLAN，记下IPv4的内容(如10.246.1.95)，填到上位机IP部分
最后写入配置并重启连接