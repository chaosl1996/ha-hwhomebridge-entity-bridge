"""
hwbridge.py - 核心桥接逻辑

重构版本，使用 ServiceRouter + VirtualDevice 架构：
- ServiceRouter 管理产品注册、匹配、路由
- VirtualDevice 聚合同一 HA device 下的多个 entity
- SN 管理从 1:1 (entity) 演进为 1:N (VirtualDevice)

兼容性：
- 保留原有的 C 回调接口 (RegHomeAssistantPyCB)
- 保留原有的 C library 调用方式
- 新增的模块不影响 C 侧的任何接口
"""

import os
import shutil
import asyncio
import platform
import psutil
import socket
import json
import threading
import logging
from ctypes import *

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_STATE_CHANGED
)

from .service_router import ServiceRouter
from .pin_manager import PINManager
from .virtual_device import SNManager
from .const import (
    SKIP_PLATFORMS,
    DOMAIN,
    ENTITY_DEVICE_PREFIX,
    ENTITY_WHITELIST_FILE,
    BRIDGEABLE_DOMAINS,
    ha_state_to_switch_value,
)
from .native_async import drain_native, submit_callback

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 全局变量
# ---------------------------------------------------------------------------

bridge_work = False
start_work = False
ghass = None
lib = None
service_router = None  # ServiceRouter 实例（替代原来的 light_plt/fan_plt 等）

hilink_bridge_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hilink_bridge")
# 运行时用户态目录，指向 HA 持久存储区 .storage/hwhomebridge/
# C SDK (HILINK_CONFIG_DIR)、device_ac、new_device.txt 均落此目录
hilink_config_dir = None
hilink_cfg_files = ("bridge.cfg",
                     "bridge_bak.cfg",
                     "hilink_cert.cfg",
                     "hilink_cert_bak.cfg",
                     "pidMap.cfg",
                     "pidMap_bak.cfg",
                     "subDevInfo.cfg",
                     "subDevInfo_bak.cfg",
                     "timer.cfg",
                     "timer_bak.cfg")

# 设备持久化（保存 device_id 而非 entity_id）
# 运行时在 start_hw_hilink_bridge 中拼接到 hilink_config_dir 下，避免污染 config 根目录
saved_device_file = None
excluded_devices_file = None
registered_device_ids = set()  # 已注册到 HiLink 的 device_id 集合
saved_device_ids = set()        # 从持久化文件恢复的 device_id 集合

# 状态缓冲区池：保持 bytes 对象引用，防止被垃圾回收导致 C 侧访问悬空指针
# C 侧会在回调返回时拷贝内容，Python 侧保持引用直到下次调用或进程结束
_char_state_bytes = {}  # {(sn, svc_id): bytes_object}

# 设备注册表监听器：device_id -> cancel callback
# 用于监听 HA device registry 的 disabled_by 变化（用户在 UI 上禁用/启用设备）
_cancel_device_registry_listeners = {}  # {device_id: cancel_callback}

# 禁用设备集合：存储被用户在 HA UI 上禁用的设备 SN
_disabled_device_sns = set()

# 排除设备集合：存储被设备管理页取消勾选的设备 SN（重启后不注册到 HiLink）
_excluded_device_sns = set()

# 实体白名单：通过配置界面"添加实体"勾选的实体集合（HomeKit Bridge 式自由接入）。
# 白名单实体在启动扫描与实体变化事件时注册为独立华为设备，无需适配器声明。
_entity_whitelist: set = set()
_entity_whitelist_file = None
_whitelist_loaded = False

# 实体级注册：已被 entity_keyword 适配器命中并注册为独立华为设备的实体集合
# 这些实体在设备级注册时被排除，避免同一实体被占用两次
_entity_claimed_entities = set()

# 设备发现锁：防止 OnBridgeStatusCB 多次触发并发发现
_discovery_lock = threading.Lock()
_discovery_in_progress = False


# ---------------------------------------------------------------------------
# 初始化
# ---------------------------------------------------------------------------

def _prepare_runtime_config(src_dir: str, dst_dir: str) -> None:
    """复制随集成发布的固定配置（阻塞 I/O，在线程池中执行）。"""
    os.makedirs(dst_dir, exist_ok=True)
    for fname in ('hilink.cfg', 'hilink_bak.cfg'):
        src = os.path.join(src_dir, fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(dst_dir, fname))


async def start_hw_hilink_bridge(hass: HomeAssistant):
    """启动 HiLink 桥接"""
    global ghass, lib, service_router

    ghass = hass

    # 初始化 ServiceRouter
    service_router = ServiceRouter()
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'config', 'product_registry.json')
    result = await service_router.load_product_registry(config_path)
    if result:
        _LOGGER.info(f"Product registry loaded successfully, "
                      f"{service_router.registry.get_product_count()} products, "
                      f"{service_router.registry.get_default_count()} defaults, "
                      f"{service_router.registry.get_adapter_count()} vendor adapters")
    else:
        _LOGGER.error("Failed to load product registry, device matching will not work")

    global hilink_config_dir, saved_device_file, excluded_devices_file

    hilink_config_dir = hass.config.path('.storage', 'hwhomebridge', 'config')

    # 将随插件发布的固定配置文件复制到运行时目录，C SDK 启动时需要这些文件
    # 始终覆盖：升级后固定配置可能有更新
    fixed_cfg_src_dir = os.path.join(hilink_bridge_path, 'config')
    await hass.async_add_executor_job(
        _prepare_runtime_config, fixed_cfg_src_dir, hilink_config_dir
    )

    os.environ['HILINK_CONFIG_DIR'] = hilink_config_dir + '/'
    saved_device_file = os.path.join(hilink_config_dir, 'new_device.txt')
    excluded_devices_file = os.path.join(hilink_config_dir, 'excluded_devices.txt')
    global _entity_whitelist_file
    _entity_whitelist_file = os.path.join(hilink_config_dir, ENTITY_WHITELIST_FILE)
    _LOGGER.info(f"hwhomebridge runtime dir: {hilink_config_dir}")

    # 加载 C 库（按 CPU 架构选择对应的 so）
    machine = platform.machine() or ""
    arch = ""
    if machine.lower() in ("x86_64", "amd64"):
        arch = "amd64"
    elif machine.lower() in ("aarch64", "arm64"):
        arch = "aarch64"

    if not arch:
        _LOGGER.error(f"Unsupported CPU architecture: {machine}, bridge will not start")
        return

    so_path = os.path.join(hilink_bridge_path, "lib", arch, "libhilink_bridge.so")
    if not os.path.exists(so_path):
        _LOGGER.error(f"SO file not found: {so_path}, bridge will not start")
        return

    _LOGGER.info(f"Loading hilink bridge so: {so_path}")
    try:
        dll = cdll.LoadLibrary
        lib = dll(so_path)
    except Exception as e:
        _LOGGER.error(f"Failed to load so {so_path}: {e}, bridge will not start")
        return
    _LOGGER.info(f"open hilink bridge so success.")

    # 设置A_C（48字节随机字符串）
    # 优先从 device_ac 文件读取已保存的 ac，避免每次启动重新生成
    device_ac_file = os.path.join(hilink_config_dir, 'device_ac')
    ac = await hass.async_add_executor_job(_load_or_create_ac, device_ac_file)
    ac_value = (c_ubyte * 48)(*ac)
    lib.HILINK_SetAutoAc(ac_value, 48)

    # 设置返回 const char* 的函数的 restype，避免 ctypes 默认按 int 截断指针
    lib.GetGatewaySN.restype = c_char_p

    # 注册 C 回调
    register_hilink_callbacks()

    # 设置 ServiceRouter 的依赖
    service_router.set_hass(hass)
    service_router.set_lib(lib)

    # 启动 C 库
    rlt = lib.main()
    _LOGGER.info(f"start hilink bridge rlt={rlt}.")

    # 监听 HA 启动完成事件
    # 注意：如果HA已经启动完成，事件不会触发，需要主动检查
    if hass.state.value == "RUNNING":
        _LOGGER.info("Home Assistant already running, directly initializing bridge")
        # HA已经启动，直接调用初始化
        await handle_started_event(None)
    else:
        _LOGGER.info("Waiting for Home Assistant to start")
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, handle_started_event)


async def handle_started_event(event):
    """HA 启动完成后的处理
    
    架构优化：移除对特定平台（xiaomi_miot）的依赖
    - 不再等待特定平台加载
    - 改为等待 HA 完全启动后直接监听状态变化
    - 设备发现逻辑移至 _discover_and_register_devices
    
    Args:
        event: 事件对象，当HA已经启动时直接调用时为None
    """
    global start_work

    _LOGGER.info("Home Assistant started, initializing bridge")
    
    # 给其他集成一些时间完成加载（可选）
    # 实际上 EVENT_HOMEASSISTANT_STARTED 已经在所有集成加载后触发
    # 这里只是添加日志便于调试
    await asyncio.sleep(2)  # 短暂延迟确保所有集成的实体都已创建
    
    _LOGGER.info("Bridge initialization complete, starting state monitoring")

    # 监听状态变化事件
    ghass.bus.async_listen(EVENT_STATE_CHANGED, handle_state_event)

    # 监听设备删除事件
    ghass.bus.async_listen(EVENT_DEVICE_REGISTRY_UPDATED, handle_device_registry_updated)

    # 监听实体注册表变化（实体新增/改名/禁用/删除时自动同步实体级设备）
    ghass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, handle_entity_registry_updated)

    start_work = True
    
    _LOGGER.info("start_work set to True")
    
    # 发现并注册设备（不再依赖 OnBridgeStatusCB 的触发）
    # OnBridgeStatusCB 可能在 HA 启动前就触发并等待 start_work，
    # 但等待循环不可靠，导致 notify_new_device 未被调用。
    # 这里直接调用确保设备发现一定执行。
    #
    # 说明：notify_new_device 会访问 device_registry，必须留在事件循环线程上；
    # 它内部的原生调用（HilinkSyncBrgDevStatus）现已由 native_async 卸载到
    # 专用线程，因此这里不会再阻塞事件循环 —— 修复前正是这一行把 HA 卡死。
    _LOGGER.info("Starting device discovery from handle_started_event")
    await async_notify_new_device(ghass)

    # 设备注册完成后，延迟同步所有设备状态到 HiLink
    # 延迟原因：C 侧在 HilinkSyncBrgDevStatus(3) 后会执行 batch bind，
    # 期间 UpdateHAStatus 调用会被 C 侧丢弃甚至导致崩溃。
    # 等待 batch bind 完成后再上报状态。
    if service_router is not None and service_router.sn_manager.get_device_count() > 0:
        _LOGGER.info("Scheduling delayed state sync for newly registered devices")
        ghass.loop.call_later(30, _delayed_resync_all_devices)



def register_hilink_callbacks():
    """向 C 侧注册所有 Python 回调。

    在 async_setup（首次启动）和 async_setup_entry（重载集成）时都会调用。
    重载时 async_unload_entry 会先 nullify 回调，这里重新注册恢复。
    """
    if lib is None:
        _LOGGER.warning("Cannot register callbacks: lib is None")
        return
    try:
        lib.RegHomeAssistantPyCB(pActionCB, pTypeCheckCB, pDevStatusCB, pBridgeStatusCB, pGetCharStateCB)
    except Exception as e:
        _LOGGER.error(f"Failed to register RegHomeAssistantPyCB: {e}")
    try:
        lib.RegPINQueryCallback(pPINQueryCB)
        _LOGGER.info("PIN query callback registered successfully")
    except AttributeError:
        _LOGGER.warning("C library does not support RegPINQueryCallback, PIN feature may not work")
    except Exception as e:
        _LOGGER.error(f"Failed to register PIN query callback: {e}")
    try:
        lib.RegGetRoomInfoCallback(pRoomInfoCB)
        _LOGGER.info("Room info callback registered successfully")
    except AttributeError:
        _LOGGER.warning("C library does not support RegGetRoomInfoCallback, device names may not be set")
    except Exception as e:
        _LOGGER.error(f"Failed to register room info callback: {e}")
    _LOGGER.info("All HiLink callbacks registered")


def nullify_hilink_callbacks():
    """将所有 C 侧回调指针置 NULL，防止 SDK 线程在解释器销毁后调用 Python 回调。

    C 侧所有回调调用点都有 NULL check，置空后 SDK 线程继续运行但不再进入 Python。
    重载集成时 async_setup_entry 会调用 register_hilink_callbacks 重新注册。
    """
    if lib is None:
        return
    try:
        lib.RegHomeAssistantPyCB(None, None, None, None, None)
    except Exception as e:
        _LOGGER.error(f"Failed to nullify RegHomeAssistantPyCB: {e}")
    try:
        lib.RegPINQueryCallback(None)
    except AttributeError:
        pass
    except Exception as e:
        _LOGGER.error(f"Failed to nullify RegPINQueryCallback: {e}")
    try:
        lib.RegGetRoomInfoCallback(None)
    except AttributeError:
        pass
    except Exception as e:
        _LOGGER.error(f"Failed to nullify RegGetRoomInfoCallback: {e}")
    _LOGGER.info("All HiLink callbacks nullified")


def stop_hw_hilink_bridge(hass: HomeAssistant):
    """停止 HiLink 桥接，删除子设备+重置网关，清理持久化文件

    在集成被永久删除（async_remove_entry）时通过 executor 调用。
    1. 遍历所有已注册子设备，逐个调用 status=2 删除云端信息
    2. 调用 C 侧 exit_brg() 重置网关并退出 SDK 后台线程
    """
    global bridge_work, start_work

    bridge_work = False
    start_work = False

    # 1. 逐个删除子设备云端信息（C 侧 exit_brg 不会级联删除子设备）
    if service_router is not None:
        all_vds = service_router.sn_manager.get_all_devices()
        for vd in all_vds:
            _LOGGER.info(f"Removing sub-device from HiLink cloud: sn={vd.sn}")
            service_router.register_device_to_hilink(vd.sn, 2)
        # 等上面这些已入队的原生调用执行完，再动 SDK 与持久化文件
        drain_native()

    # 2. 调用 C 侧 exit_brg() 重置网关并退出后台线程
    if lib is not None:
        try:
            rlt = lib.exit_brg()
            _LOGGER.info(f"exit_brg() = {rlt}")
        except Exception as e:
            _LOGGER.error(f"Failed to call exit_brg: {e}")

    # 清理 Python 侧状态
    if service_router is not None:
        service_router.sn_manager.clear()
    registered_device_ids.clear()
    saved_device_ids.clear()
    _excluded_device_sns.clear()

    # 清理 HA 设备注册表条目（调度到事件循环执行，因为可能在后台线程调用）
    ghass.loop.call_soon_threadsafe(_cleanup_all_device_entries_async)

    # 删除持久化文件（与 OnBridgeStatusCB devStatus==9 路径一致）
    if saved_device_file and os.path.exists(saved_device_file):
        os.remove(saved_device_file)
    if excluded_devices_file and os.path.exists(excluded_devices_file):
        os.remove(excluded_devices_file)
    for filename in hilink_cfg_files:
        onefile = os.path.join(hilink_config_dir, filename)
        if os.path.exists(onefile):
            os.remove(onefile)

    _LOGGER.info("HiLink bridge stopped, gateway removed from cloud")


# ---------------------------------------------------------------------------
# C 回调函数
# ---------------------------------------------------------------------------

def OnPyActionCB(sn_data, payload_data):
    """C 回调：HiLink 控制命令到达

    通过 ServiceRouter 路由到正确的 entity。
    """
    sn = bytes.decode(sn_data)
    payload = bytes.decode(payload_data)
    _LOGGER.info(f"=== OnPyActionCB called, sn={sn}, payload={payload}")

    # 禁用设备不处理控制命令
    if _is_device_disabled(sn):
        _LOGGER.info(f"OnPyActionCB: device {sn} is disabled, ignoring control command")
        return

    if service_router is not None:
        result = service_router.route_action(sn, payload)
        if not result:
            _LOGGER.warning(f"OnPyActionCB: route_action failed for sn={sn}, payload={payload}")
    else:
        _LOGGER.error("OnPyActionCB: service_router not initialized")
        _LOGGER.warning(f"OnPyActionCB: route_action failed for sn={sn}, payload={payload}")


def OnTypeCheckCB(sn_data):
    """C 回调：查询设备类型索引

    在新架构中，通过 SN 查找 VirtualDevice，
    然后根据产品定义返回产品索引。
    但由于 C 侧的 map_prodIds 数组仍然是基于索引的，
    这里需要一个从 PID 到索引的映射。
    """
    sn = bytes.decode(sn_data)

    if service_router is None:
        return -1

    vd = service_router.sn_manager.get_by_sn(sn)
    if vd is None:
        return -1

    # 查找 PID 在 C 侧 map_prodIds 数组中的索引
    pid = vd.product.pid
    pid_index = _get_pid_index(pid)
    if pid_index < 0:
        _LOGGER.warning(f"OnTypeCheckCB: PID {pid} not found in C-side map_prodIds")
        return -1

    return pid_index


def OnDevStatusCB(sn_data, svcId):
    """C 回调：查询设备状态
    
    根据不同的服务类型返回相应的状态值：
    - switch: 返回 0 或 1
    - brightness: 返回 0-100 的亮度值
    - 其他数值型服务：返回对应的数值
    
    特殊处理：当 switch 服务映射到 button entity 时，
    button 没有 on/off 状态，需要使用缓存的 switch_state。
    """
    sn = bytes.decode(sn_data)

    if service_router is None:
        return 0

    vd = service_router.sn_manager.get_by_sn(sn)
    if vd is None:
        return 0

    svc_id_decoded = bytes.decode(svcId) if isinstance(svcId, bytes) else svcId

    # 通过 VirtualDevice 查找对应 entity 的状态
    entity_id = vd.get_entity_for_service(svc_id_decoded)
    if entity_id is None:
        # 默认用第一个 service 的 entity
        entity_id = vd.get_entity_for_service("switch")

    if entity_id and ghass:
        state = ghass.states.get(entity_id)
        domain = entity_id.split('.')[0] if entity_id else ""
        
        # 特殊处理：button/select 域没有 on/off 状态，使用缓存的 switch_state
        # button: 电饭煲取消按钮（小米电饭煲）
        # select: 电饭煲工作状态 select（美的电饭煲），通过 text_to_enum 映射后缓存
        if svc_id_decoded == "switch" and domain in ("button", "select"):
            _LOGGER.debug(f"OnDevStatusCB: {domain} entity {entity_id}, using cached switch_state={vd.switch_state}")
            return vd.switch_state

        # lock 域：状态归一化（unlocked/unlocking/jammed → 1，locked/locking → 0）
        if domain == "lock" and state is not None:
            value = ha_state_to_switch_value("lock", state.state)
            _LOGGER.debug(f"OnDevStatusCB: lock entity {entity_id}, state={state.state}, value={value}")
            return value

        # brightness 服务：返回亮度值 (0-100)
        if svc_id_decoded == "brightness":
            if state and state.state == 'on':
                brightness = state.attributes.get('brightness', 0)
                # HA 的亮度范围是 0-255，需要转换为华为的 0-100
                brightness_huawei = int(brightness * 100 / 255) if brightness else 0
                _LOGGER.debug(f"OnDevStatusCB: brightness entity {entity_id}, HA brightness={brightness}, Huawei brightness={brightness_huawei}")
                return brightness_huawei
            else:
                return 0
        
        # 普通处理：从 entity state 读取
        if state and state.state == 'on':
            return 1

    return 0


def _delayed_resync_all_devices():
    """延迟重新同步所有设备状态到 HiLink

    在 OnBridgeStatusCB(devStatus=1) 时调度，延迟 30 秒执行。
    此时 C 侧的 batch bind（批量绑定子设备到云端）应该已完成，
    UpdateHAStatus 调用不会再被 "batch ops priority time" 丢弃。
    """
    if not bridge_work:
        _LOGGER.info("Delayed resync skipped: bridge is offline")
        return
    if service_router is None:
        return
    _LOGGER.info("Starting delayed state re-sync for all devices")
    for vd in service_router.sn_manager.get_all_devices():
        if _is_device_disabled(vd.sn):
            _LOGGER.debug(f"Skipping disabled device during resync: sn={vd.sn}")
            continue
        service_router.sync_device_state(vd)
        _LOGGER.info(f"Re-synced state for sn={vd.sn} after gateway online (delayed)")


def OnGetCharStateCB(sn_data, svcId):
    """C 回调：查询指定服务的状态，返回 JSON 字符串

    供 HilinkGetBrgDevCharState 使用，通过 ServiceRouter
    查询对应 VirtualDevice 的 entity 状态，返回符合 profile 的 JSON。

    Args:
        sn_data: 设备 SN（C 字符串）
        svcId: 服务 ID（C 字符串）

    Returns:
        bytes 对象（自动转换为 c_char_p），如 '{"on":1}' 或 '{"brightness":50}'
        查询失败返回 None
        
    注意：
        - C 侧会在回调返回时立即拷贝内容
        - Python 侧缓存 bytes 对象防止过早被垃圾回收
        - 下次调用同一 (sn, svc_id) 时会覆盖旧的 bytes 对象
    """
    sn = bytes.decode(sn_data)
    svc_id_decoded = bytes.decode(svcId) if isinstance(svcId, bytes) and svcId else ""

    _LOGGER.debug(f"OnGetCharStateCB: sn={sn}, svcId={svc_id_decoded}")

    if service_router is None:
        return None

    result = service_router.get_char_state(sn, svc_id_decoded)
    if result is not None:
        _LOGGER.debug(f"OnGetCharStateCB: sn={sn}, svcId={svc_id_decoded}, result={result}")
        # 缓存 bytes 对象，防止在 C 侧拷贝前被垃圾回收
        # C 侧会在回调返回时立即拷贝内容，下次调用时覆盖此缓存
        result_bytes = result.encode('utf-8')
        key = (sn, svc_id_decoded)
        _char_state_bytes[key] = result_bytes
        return result_bytes
    
    return None


def OnBridgeStatusCB(status):
    """C 回调：桥接状态变化

    本函数运行在 SDK 自己的线程上，且 SDK 可能在持锁状态下回调进来。因此这里
    不做任何同步原生调用 —— 只把活儿丢给独立线程，回调立即返回。

    已确证：`HilinkSyncBrgDevStatus` 会在调用者线程上阻塞等待 SDK 内部锁；若在
    事件循环线程上直接调用，整个 HA 会失去响应。本回调也一律不与业务调用共用
    线程：处理体里的 `HILINK_GetDevStatus()` 同样要拿那把锁。
    """
    submit_callback(_handle_bridge_status, status)


def _handle_bridge_status(status):
    """在专用线程中处理桥接状态（由 OnBridgeStatusCB 调度）

    原生调用与耗时操作都在这里完成，避免在 SDK 回调线程上重入 SDK 锁。
    """
    global bridge_work, _discovery_in_progress

    if lib is None:
        return

    devStatus = lib.HILINK_GetDevStatus()
    _LOGGER.info(f"=== hwbridge status is {status}, dev status is {devStatus}.")

    if 1 == devStatus:
        bridge_work = True

        if not start_work:
            return

        if ghass is not None:
            # 防止 C 侧多次触发 devStatus=1 导致并发发现
            with _discovery_lock:
                if _discovery_in_progress:
                    _LOGGER.info("Gateway online, but discovery already in progress, skip")
                    return
                _discovery_in_progress = True

            def _discover_job():
                global _discovery_in_progress

                async def _run():
                    global _discovery_in_progress
                    try:
                        _LOGGER.info("Gateway back online, re-discovering devices")
                        await async_notify_new_device(ghass)
                    finally:
                        with _discovery_lock:
                            _discovery_in_progress = False

                try:
                    ghass.async_create_task(_run())
                except Exception as e:
                    _LOGGER.error(f"Failed to schedule discovery: {e}")
                    with _discovery_lock:
                        _discovery_in_progress = False

            try:
                # 设备发现要访问 device_registry，必须回到 HA 事件循环线程执行；
                # 其中的原生调用已由 native_async 卸载，不会阻塞事件循环。
                ghass.loop.call_soon_threadsafe(_discover_job)
            except Exception as e:
                _LOGGER.error(f"Failed to schedule discovery: {e}")
                with _discovery_lock:
                    _discovery_in_progress = False

            # 网关上线后，对所有已注册的 VirtualDevice 重新同步状态
            # notify_new_device 会跳过已注册设备，但它们的初始状态
            # 可能因网关未上线而未成功上报
            #
            # 注意：网关上线后 C 侧会执行 batch bind（批量绑定子设备到云端），
            # 期间 UpdateHAStatus 调用会被 C 侧丢弃（batch ops priority time,
            # ignore information report）。需要延迟等到 batch bind 完成后再
            # 上报状态，否则状态上报会被全部丢弃。
            if service_router is not None:
                _LOGGER.info("Scheduling delayed state re-sync (waiting for batch bind to complete)")
                try:
                    ghass.loop.call_soon_threadsafe(
                        ghass.loop.call_later, 30, _delayed_resync_all_devices
                    )
                except Exception as e:
                    _LOGGER.error(f"Failed to schedule resync: {e}")

    elif 9 == devStatus:
        bridge_work = False
        if start_work:
            registered_device_ids.clear()
            saved_device_ids.clear()
            _excluded_device_sns.clear()
            if saved_device_file and os.path.exists(saved_device_file):
                os.remove(saved_device_file)
            if excluded_devices_file and os.path.exists(excluded_devices_file):
                os.remove(excluded_devices_file)
            for filename in hilink_cfg_files:
                onefile = os.path.join(hilink_config_dir, filename)
                if os.path.exists(onefile):
                    os.remove(onefile)
            _LOGGER.info("Bridge went offline (devStatus=9) after startup, cleaned persisted files")
        else:
            _LOGGER.info("devStatus=9 during startup, skipping persisted file cleanup")


# 注册 C 回调的 ctypes 类型
BRG_ACTION_FUNC = CFUNCTYPE(None, c_char_p, c_char_p)
pActionCB = BRG_ACTION_FUNC(OnPyActionCB)

BRG_TYPECHECK_FUNC = CFUNCTYPE(c_int, c_char_p)
pTypeCheckCB = BRG_TYPECHECK_FUNC(OnTypeCheckCB)

BRG_DEVSTATUS_FUNC = CFUNCTYPE(c_int, c_char_p, c_char_p)
pDevStatusCB = BRG_DEVSTATUS_FUNC(OnDevStatusCB)

BRG_GETCHARSTATE_FUNC = CFUNCTYPE(c_char_p, c_char_p, c_char_p)
pGetCharStateCB = BRG_GETCHARSTATE_FUNC(OnGetCharStateCB)

BRG_NOTIFYSTATUS_FUNC = CFUNCTYPE(None, c_int)
pBridgeStatusCB = BRG_NOTIFYSTATUS_FUNC(OnBridgeStatusCB)


# ---------------------------------------------------------------------------
# PIN查询回调函数（供C侧SDK调用）
# ---------------------------------------------------------------------------

def OnPINQueryCB():
    """C回调：查询当前PIN码
    
    当SDK收到智慧生活APP的PIN校验请求时，调用此函数获取正确的PIN码。
    
    Returns:
        int: 当前有效的8位PIN码整数
        0: 无有效PIN码或已过期
    """
    pin = PINManager.get_current_pin()
    if pin:
        _LOGGER.info(f"C-side queried PIN: {pin}")
        return pin
    else:
        _LOGGER.warning("C-side queried PIN, but no valid PIN available")
        return 0


PIN_QUERY_FUNC = CFUNCTYPE(c_int)
pPINQueryCB = PIN_QUERY_FUNC(OnPINQueryCB)


# ---------------------------------------------------------------------------
# 房间信息回调函数（供C侧SDK调用，用于获取设备名和房间名）
# ---------------------------------------------------------------------------

_room_info_lock = threading.Lock()


def OnGetRoomInfoCB(sn_ptr, roomName_ptr, devName_ptr):
    """C回调：根据 SN 获取设备的房间名和设备名

    C 侧 SDK 在注册设备上云时需要调用此回调获取设备名称。

    Args:
        sn_ptr: 设备 SN 的指针（c_void_p，实际指向 C 字符串）
        roomName_ptr: 房间名输出缓冲区（C 侧分配，40 bytes）
        devName_ptr: 设备名输出缓冲区（C 侧分配，64 bytes）
    """
    if sn_ptr is None or devName_ptr is None:
        return

    # c_void_p 参数需要手动读取字符串
    try:
        sn_addr = cast(sn_ptr, POINTER(c_char))
        sn = string_at(sn_addr).decode('utf-8')
    except Exception:
        return

    if not sn or service_router is None:
        return

    with _room_info_lock:
        # 1. 从 SN 查找 VirtualDevice
        vd = service_router.sn_manager.get_by_sn(sn)
        if vd is None:
            return

        # 2. 从 HA device_registry 获取设备名称和区域名称
        # 设备名优先级：桥接设备条目 name_by_user > 原始 HA 设备 name_by_user/name
        # 房间名优先级：桥接设备条目 area_id > 原始 HA 设备 area_id
        dev_name = ""
        room_name = ""
        if ghass is not None:
            try:
                dev_reg = dr.async_get(ghass)
                area_reg = ar.async_get(ghass)
                entries = ghass.config_entries.async_entries(DOMAIN)
                entry_id = entries[0].entry_id if entries else None

                # 优先：桥接设备条目的 name_by_user 和 area_id
                bridge_entry = None
                if entry_id:
                    bridge_entry = dev_reg.async_get_device(
                        identifiers={(DOMAIN, entry_id, vd.sn)}
                    )
                    if bridge_entry and bridge_entry.name_by_user:
                        dev_name = bridge_entry.name_by_user
                    elif bridge_entry and bridge_entry.name:
                        # 桥接条目创建时以注册名（实体级为实体名）作为 name
                        dev_name = bridge_entry.name

                # 其次：原始 HA 设备的 name_by_user 或 name
                orig_entry = None
                if not dev_name:
                    orig_entry = dev_reg.async_get(vd.ha_device_id)
                    if orig_entry:
                        dev_name = orig_entry.name_by_user or orig_entry.name or ""

                # 再次：注册时缓存的名称（实体级白名单设备的 ha_device_id 为伪 ID，
                # device_registry 中无对应原始设备，用 vd.name 兜底）
                if not dev_name and vd.name:
                    dev_name = vd.name

                # 房间名：优先从桥接设备条目获取 area_id，其次从原始设备
                area_id = None
                if bridge_entry and bridge_entry.area_id:
                    area_id = bridge_entry.area_id
                elif orig_entry is None:
                    orig_entry = dev_reg.async_get(vd.ha_device_id)
                if not area_id and orig_entry and orig_entry.area_id:
                    area_id = orig_entry.area_id

                if area_id:
                    area = area_reg.async_get_area(area_id)
                    if area and area.name:
                        room_name = area.name
            except Exception:
                pass

        # 3. 将设备名写入 devName 缓冲区（64 bytes）
        if dev_name:
            dev_name_bytes = dev_name.encode('utf-8')
            # 截断到 63 字节（留 1 字节给 \0），SUB_DEV_NAME_MAX_LEN=64
            if len(dev_name_bytes) >= 64:
                dev_name_bytes = dev_name_bytes[:63]
            # 将 c_void_p 转换为可写的字节数组，然后写入设备名
            devName_arr = cast(devName_ptr, POINTER(c_ubyte * 64)).contents
            for i, b in enumerate(dev_name_bytes):
                devName_arr[i] = b
            devName_arr[len(dev_name_bytes)] = 0  # null terminate

        # 4. 将房间名写入 roomName 缓冲区（40 bytes）
        if room_name and roomName_ptr is not None:
            room_name_bytes = room_name.encode('utf-8')
            # 截断到 39 字节（留 1 字节给 \0），ROOM_NAME_MAX_LEN=40
            if len(room_name_bytes) >= 40:
                room_name_bytes = room_name_bytes[:39]
            roomName_arr = cast(roomName_ptr, POINTER(c_ubyte * 40)).contents
            for i, b in enumerate(room_name_bytes):
                roomName_arr[i] = b
            roomName_arr[len(room_name_bytes)] = 0  # null terminate

# C 回调签名：void FuncGetRoomInfoCB(char* sn, char* roomName, char* devName)
ROOM_INFO_FUNC = CFUNCTYPE(None, c_void_p, c_void_p, c_void_p)
pRoomInfoCB = ROOM_INFO_FUNC(OnGetRoomInfoCB)

# ---------------------------------------------------------------------------
# 设备发现与注册
# ---------------------------------------------------------------------------

def _load_persisted_state() -> None:
    """加载持久化状态（阻塞 I/O，必须在线程池中执行）。"""
    # 加载持久化的设备列表
    if saved_device_file and os.path.exists(saved_device_file):
        with open(saved_device_file, 'r') as f:
            for line in f:
                device_id = line.strip()
                if device_id:
                    saved_device_ids.add(device_id)
        _LOGGER.info(f"Loaded {len(saved_device_ids)} saved device IDs")
    else:
        _LOGGER.warning(f"saved_device_file is not set (value={saved_device_file}), "
                        "persisted device list will not be loaded")

    # 加载排除设备列表（设备管理页取消勾选的设备，重启后不注册到 HiLink）
    if excluded_devices_file and os.path.exists(excluded_devices_file):
        with open(excluded_devices_file, 'r') as f:
            for line in f:
                sn = line.strip()
                if sn:
                    _excluded_device_sns.add(sn)
        _LOGGER.info(f"Loaded {len(_excluded_device_sns)} excluded device SNs")

    # 加载实体白名单（配置界面"添加实体"勾选的实体，重启后自动重新注册）
    _load_entity_whitelist()


async def async_notify_new_device(hass: HomeAssistant) -> None:
    """在线程池加载持久化状态后，回到事件循环执行设备发现。"""
    await hass.async_add_executor_job(_load_persisted_state)
    notify_new_device(hass)


def notify_new_device(hass: HomeAssistant):
    """发现并注册新设备

    核心改动：使用 ServiceRouter 的聚合逻辑替代原来的
    逐 entity 注册方式。新的方式按 device 维度注册，
    一个 HA device 对应一个 VirtualDevice（一个 SN）。
    """
    # 通过 HA 的 device_registry 和 entity_registry 发现设备
    _discover_and_register_devices(hass)


def _discover_and_register_devices(hass: HomeAssistant):
    """发现并注册 HA device 到 HiLink

    架构优化：移除对特定平台的依赖
    
    核心流程：
    1. 从 HA 的 device_registry 中获取所有设备
    2. 对每个设备，通过 product_matcher 尝试匹配产品
    3. 如果匹配成功，通过 ServiceRouter 注册
    4. 注册成功后同步到 HiLink
    
    过滤策略：
    - 跳过没有实体的设备
    - 跳过无法匹配产品定义的设备（静默跳过，不报错）
    - 支持任意来源的设备（xiaomi/tuya/zigbee/mqtt等）
    """
    if service_router is None:
        _LOGGER.error("ServiceRouter not initialized, cannot discover devices")
        return

    device_reg = dr.async_get(hass)
    entity_reg = er.async_get(hass)

    # 获取所有设备（不再限制为特定平台）
    all_devices = list(device_reg.devices)

    _LOGGER.info(f"Starting device discovery, total {len(all_devices)} devices in registry")

    # Phase 0：实体级注册 —— 遍历所有未禁用实体，凡被 entity_keyword 适配器
    # 命中的实体注册为独立华为设备（一个实体一个 SN）。
    # 未命中的实体静默跳过，不影响原有设备级注册。
    entity_claimed_count = 0
    for entry in list(entity_reg.entities.values()):
        if _register_single_entity_device(entry.entity_id):
            entity_claimed_count += 1
    if entity_claimed_count:
        _LOGGER.info(f"Entity-level registration: {entity_claimed_count} entities "
                     f"registered as standalone Huawei devices")

    registered_count = 0
    skipped_count = 0
    
    # 对每个 device，调用 _register_single_device
    # 注意：注册过程中会向 device registry 写入桥接设备条目，
    # 必须先快照列表，避免迭代时字典变化
    for device in all_devices:
        result = _register_single_device(device.id)
        if result:
            registered_count += 1
        else:
            skipped_count += 1
    
    _LOGGER.info(f"Device discovery complete: {registered_count} registered, "
                 f"{skipped_count} skipped")


def _register_single_device(device_id: str, reuse_sn: str = None, is_update: bool = False) -> bool:
    """注册单个设备到 HiLink
    
    从 HA 的 device_registry 和 entity_registry 收集设备信息，
    通过 ServiceRouter 注册到 HiLink。
    
    Args:
        device_id: HA 的 device_id
        reuse_sn: 复用指定的 SN（用于设备更新场景）
        is_update: 是否为更新场景（True 则不保存到持久化文件）
    
    Returns:
        True 表示注册成功，False 表示跳过或失败
    """
    if service_router is None:
        _LOGGER.error("ServiceRouter not initialized, cannot register device")
        return False
    
    if ghass is None:
        return False
    
    # 防重复注册：如果设备已注册且不是更新场景，跳过
    if not is_update and device_id in registered_device_ids:
        _LOGGER.debug(f"Device {device_id} already registered, skip")
        return False

    # 预生成 SN 用于排除检查（排除列表存储的是 SN，不是 device_id）
    expected_sn = SNManager.generate_sn(device_id) if not reuse_sn else reuse_sn
    is_excluded = not is_update and expected_sn in _excluded_device_sns
    if is_excluded:
        _LOGGER.info(f"Device {device_id} (sn={expected_sn}) is excluded, will register to SNManager only")
    device_reg = dr.async_get(ghass)
    entity_reg = er.async_get(ghass)
    
    device_entry = device_reg.async_get(device_id)
    if not device_entry:
        _LOGGER.debug(f"Device {device_id} not found in registry")
        return False
    
    # 收集该 device 下的所有 entity
    device_entities = er.async_entries_for_device(entity_reg, device_id)
    
    # 跳过没有实体的设备
    if not device_entities:
        _LOGGER.debug(f"Device {device_id} has no entities, skipping")
        return False
    
    entity_list = []
    for entry in device_entities:
        # 跳过来自反向桥接集成（如 huawei_smarthome）的实体，避免循环接入
        if getattr(entry, "platform", None) in SKIP_PLATFORMS:
            _LOGGER.debug(f"Skipping entity {entry.entity_id} from platform '{entry.platform}' to avoid bridge loop")
            continue

        # 已被实体级注册占用的实体不参与设备级注册
        if entry.entity_id in _entity_claimed_entities:
            _LOGGER.debug(f"Entity {entry.entity_id} claimed by entity-level registration, "
                          f"excluded from device-level registration")
            continue

        # 动态新增场景：实体若被 entity_keyword 适配器命中，拆分为独立华为设备
        if _register_single_entity_device(entry.entity_id, is_update=is_update):
            continue

        state = ghass.states.get(entry.entity_id)
        entity_name = state.name if state and hasattr(state, 'name') else ""
        
        # device_class 从两个来源获取：1) RegistryEntry 2) State.attributes
        device_class = entry.device_class
        if not device_class and state:
            device_class = state.attributes.get('device_class')
        
        entity_list.append({
            "entity_id": entry.entity_id,
            "domain": entry.domain,
            "device_class": device_class,
            "name": entity_name,
        })

    # 过滤后若无可用实体，跳过该设备
    if not entity_list:
        _LOGGER.debug(f"Device {device_id} has no eligible entities after platform filter, skipping")
        return False

    # 构建设备信息
    model = device_entry.model or ""
    name = device_entry.name_by_user or device_entry.name or ""
    manufacturer = device_entry.manufacturer or ""

    _LOGGER.debug(f"Registering device: id={device_id}, name={name}, model={model}, "
                  f"manufacturer={manufacturer}, entities={len(entity_list)}, "
                  f"reuse_sn={reuse_sn}, is_update={is_update}")
    
    # 通过 ServiceRouter 注册（内部会通过 product_matcher 匹配）
    # 如果匹配失败，register_device 会返回 None
    vd = service_router.register_device(
        device_id=device_id,
        device_name=name,
        entity_list=entity_list,
        model=model,
        manufacturer=manufacturer,
        reuse_sn=reuse_sn
    )

    if vd is not None:
        if is_excluded:
            vd.online = False
            _LOGGER.info(f"Device registered to SNManager only (excluded): sn={vd.sn}, device_id={device_id}")
            return True

        # 注册到 HiLink
        if is_update:
            # 更新场景：设备已在线，status=1
            service_router.register_device_to_hilink(vd.sn, 1)
        elif device_id in saved_device_ids:
            # 已知设备，status=1
            service_router.register_device_to_hilink(vd.sn, 1)
        else:
            # 新设备，先用status=3注册，再调用status=1确认上线
            service_router.register_device_to_hilink(vd.sn, 3)
            service_router.register_device_to_hilink(vd.sn, 1)
            _save_device_id(device_id)

        registered_device_ids.add(device_id)

        if _is_device_disabled(vd.sn):
            vd.online = False
            service_router.register_device_to_hilink(vd.sn, 0)
            _LOGGER.info(f"Device {device_id} (sn={vd.sn}) is disabled, reported offline")
        else:
            vd.online = True

        _create_bridge_device_entry(vd, name, model, manufacturer)

        _LOGGER.info(f"Device registered, state sync deferred: sn={vd.sn}, device_id={device_id}, "
                     f"name={name}, model={model}")
        return True
    else:
        # 匹配失败，静默跳过
        _LOGGER.debug(f"Device {device_id} ({name}, model={model}) did not match any product, skipping")
        return False


def _register_single_entity_device(entity_id: str, reuse_sn: str = None,
                                   is_update: bool = False) -> bool:
    """将单个实体注册为独立的华为设备（实体级注册）

    仅当实体被某适配器的 entity_keyword 规则命中时才会实际注册；
    否则静默返回 False，不影响原有设备级注册流程。

    实体级设备使用伪 device_id（"entity::<entity_id>"），SN 由其哈希生成，
    与设备级注册互不冲突。注册成功后实体加入 _entity_claimed_entities，
    后续设备级注册会排除该实体。

    Args:
        entity_id: HA entity ID
        reuse_sn: 复用指定的 SN
        is_update: 是否为更新场景（True 则不保存到持久化文件）

    Returns:
        True 表示注册成功，False 表示未命中或跳过
    """
    if service_router is None or ghass is None:
        return False

    pseudo_device_id = f"{ENTITY_DEVICE_PREFIX}{entity_id}"

    # 防重复注册
    if not is_update and pseudo_device_id in registered_device_ids:
        return False

    entity_reg = er.async_get(ghass)
    entry = entity_reg.entities.get(entity_id)
    if entry is None:
        return False

    # 禁用实体与反向桥接平台的实体不注册
    if entry.disabled_by is not None:
        return False
    if getattr(entry, "platform", None) in SKIP_PLATFORMS:
        return False

    # 实体名：优先状态对象的 name，其次注册表 original_name
    state = ghass.states.get(entity_id)
    entity_name = state.name if state and hasattr(state, 'name') else ""
    if not entity_name:
        entity_name = entry.original_name or entity_id

    device_class = entry.device_class
    if not device_class and state:
        device_class = state.attributes.get('device_class')

    entity_list = [{
        "entity_id": entity_id,
        "domain": entry.domain,
        "device_class": device_class,
        "name": entity_name,
    }]

    expected_sn = SNManager.generate_sn(pseudo_device_id) if not reuse_sn else reuse_sn
    is_excluded = not is_update and expected_sn in _excluded_device_sns

    # 白名单直通：配置界面勾选的实体无需适配器声明，按 domain 选品类直接注册
    # （light → 002 全功能，其余 → 008 on/off 包装）
    if not reuse_sn and entity_id in _entity_whitelist:
        if entity_list[0].get("domain") not in BRIDGEABLE_DOMAINS:
            _LOGGER.debug(f"Entity {entity_id} domain not bridgeable, "
                          f"skip whitelist registration")
            return False
        vd = service_router.register_direct_entity(pseudo_device_id, entity_name, entity_list)
    else:
        # entity_level=True：仅 entity_keyword 适配器参与匹配（显式声明才注册），
        # auto_match 等兜底策略不生效，避免把所有同类实体都注册成独立设备
        vd = service_router.register_device(
            device_id=pseudo_device_id,
            device_name=entity_name,
            entity_list=entity_list,
            model="",
            manufacturer="",
            reuse_sn=reuse_sn,
            entity_level=True,
        )

    if vd is None:
        # 白名单注册失败或没有实体级适配器命中该实体，静默返回
        return False

    if is_excluded:
        vd.online = False
        _entity_claimed_entities.add(entity_id)
        _LOGGER.info(f"Entity-level device registered to SNManager only (excluded): "
                     f"entity={entity_id}, sn={vd.sn}")
        return True

    if is_update:
        service_router.register_device_to_hilink(vd.sn, 1)
    elif pseudo_device_id in saved_device_ids:
        # 已知设备，status=1
        service_router.register_device_to_hilink(vd.sn, 1)
    else:
        # 新设备，先用status=3注册，再调用status=1确认上线
        service_router.register_device_to_hilink(vd.sn, 3)
        service_router.register_device_to_hilink(vd.sn, 1)
        _save_device_id(pseudo_device_id)

    registered_device_ids.add(pseudo_device_id)
    _entity_claimed_entities.add(entity_id)

    if _is_device_disabled(vd.sn):
        vd.online = False
        service_router.register_device_to_hilink(vd.sn, 0)
        _LOGGER.info(f"Entity-level device {entity_id} (sn={vd.sn}) is disabled, reported offline")
    else:
        vd.online = True

    _create_bridge_device_entry(vd, entity_name, "", "")

    _LOGGER.info(f"Entity-level device registered: entity={entity_id}, sn={vd.sn}, "
                 f"pid={vd.product.pid}, name={entity_name}")
    return True


def _remove_entity_device(entity_id: str):
    """注销实体级设备（实体被删除/禁用时调用）

    上报 HiLink 删除（status=2），清理 SNManager 与桥接设备条目。
    """
    if service_router is None:
        return

    pseudo_device_id = f"{ENTITY_DEVICE_PREFIX}{entity_id}"
    vd = service_router.unregister_device(pseudo_device_id)
    if vd is not None:
        registered_device_ids.discard(pseudo_device_id)
        _entity_claimed_entities.discard(entity_id)
        _remove_bridge_device_entry(vd.sn)
        _LOGGER.info(f"Entity-level device removed: entity={entity_id}, sn={vd.sn}")


def handle_entity_registry_updated(event):
    """处理 HA 实体注册表变化事件，同步实体级设备

    事件类型处理：
    - remove: 注销对应的实体级华为设备
    - update + disabled_by: 实体被禁用时注销，启用时重新注册
    - update + entity_id 变化（重命名）: 注销旧实体设备并注册新实体
    - create / update: 延迟尝试注册（entity_keyword 适配器未命中时静默跳过）
    """
    if not bridge_work or service_router is None or ghass is None:
        return

    data = event.data
    action = data.get('action')
    entity_id = data.get('entity_id')
    if not entity_id:
        return

    if action == 'remove':
        _remove_entity_device(entity_id)
        return

    if action == 'update':
        # 实体重命名：HA 会以新 entity_id 创建条目并携带 old_entity_id
        old_entity_id = data.get('old_entity_id')
        if old_entity_id and old_entity_id != entity_id:
            _remove_entity_device(old_entity_id)
        # 实体被禁用：注销对应的实体级设备
        changes = data.get('changes', {})
        if 'disabled_by' in changes:
            entity_reg = er.async_get(ghass)
            entry = entity_reg.entities.get(entity_id)
            if entry is not None and entry.disabled_by is not None:
                _remove_entity_device(entity_id)
                return

    # 延迟注册，等待实体状态就绪；未命中适配器时静默跳过
    ghass.loop.call_later(2, lambda: _register_single_entity_device(entity_id))


# ---------------------------------------------------------------------------
# 状态变化处理
# ---------------------------------------------------------------------------

def handle_state_event(event):
    """处理 HA state change 事件，将状态同步到 HiLink"""
    if 'entity_id' not in event.data:
        return

    entity_id = event.data['entity_id']
    
    if not bridge_work:
        return

    # 通过 ServiceRouter 查找 entity 所属的 VirtualDevice
    if service_router is None:
        return

    vd = service_router.sn_manager.get_virtual_device_by_entity(entity_id)
    if vd is None:
        return

    # 禁用设备不转发状态变化
    if _is_device_disabled(vd.sn):
        return

    old_state = event.data['old_state']
    new_state = event.data['new_state']

    # 处理设备离线状态
    if new_state and new_state.state == 'unavailable':
        if vd.online:
            vd.online = False
            service_router.register_device_to_hilink(vd.sn, 0)
            _LOGGER.info(f"Device {entity_id} went offline, notified HiLink")
        return

    # 处理设备恢复在线
    if old_state and old_state.state == 'unavailable':
        if not vd.online:
            vd.online = True
            service_router.register_device_to_hilink(vd.sn, 1)
            _LOGGER.info(f"Device {entity_id} came back online, notified HiLink")

    # 同步状态到 HiLink
    if vd.online:
        service_router.report_state(vd.sn, entity_id, new_state)

def handle_device_registry_updated(event):
    """处理 HA 设备注册表变化事件

    支持三种事件类型：
    - create: 新设备接入，自动注册到 HiLink
    - update: 设备信息更新，重新匹配并注册
    - remove: 设备删除，从 HiLink 注销

    注意：本集成自己创建的桥接设备条目（identifiers 中含 DOMAIN + sn）
    的 disabled_by 变化由 _on_device_registry_updated 专门处理，
    此处跳过这些事件避免冲突。
    """
    if not bridge_work:
        return

    if service_router is None:
        return

    event_type = event.data.get('action')
    device_id = event.data.get('device_id')

    if not event_type or not device_id:
        return

    # 跳过本集成自己创建的桥接设备条目
    if ghass is not None:
        dev_reg = dr.async_get(ghass)
        dev_entry = dev_reg.async_get(device_id)
        if dev_entry is not None:
            entries = ghass.config_entries.async_entries(DOMAIN)
            entry_id = entries[0].entry_id if entries else None
            if entry_id and dev_entry.config_entry_id == entry_id:
                for ident in dev_entry.identifiers:
                    if len(ident) == 3 and ident[0] == DOMAIN and ident[1] == entry_id:
                        sn = ident[2]
                        changes = event.data.get('changes', {})
                        if event_type == 'update' and 'disabled_by' in changes:
                            _LOGGER.debug(f"Skipping bridge device entry update (disabled_by): device_id={device_id}")
                            return
                        if event_type == 'update' and 'name_by_user' in changes:
                            _LOGGER.info(f"Bridge device name changed, re-registering: sn={sn}")
                            vd = service_router.sn_manager.get_by_sn(sn)
                            if vd is not None and vd.online:
                                service_router.register_device_to_hilink(sn, 1)
                                service_router.sync_device_state(vd)
                            return
                        if event_type == 'update':
                            _LOGGER.debug(f"Skipping bridge device entry update: device_id={device_id}")
                            return

    _LOGGER.debug(f"Device registry event: action={event_type}, device_id={device_id}")

    if event_type == 'create':
        _handle_new_device_event(device_id)
    elif event_type == 'update':
        _handle_device_update_event(device_id, event)
    elif event_type == 'remove':
        _handle_device_remove_event(device_id)


def _handle_new_device_event(device_id: str):
    """处理新设备创建事件
    
    新设备创建时，实体可能还未完全加载，延迟处理以确保实体就绪。
    """
    if device_id in registered_device_ids:
        _LOGGER.debug(f"Device {device_id} already registered, skip create event")
        return
    
    _LOGGER.info(f"New device created in HA: device_id={device_id}, scheduling registration")
    
    # 延迟处理：等待实体的创建完成
    # 使用 hass.loop.call_later 或 asyncio.create_task 实现
    # 这里用同步延迟，因为回调可能在后台线程
    if ghass:
        ghass.loop.call_later(2, lambda: _register_single_device(device_id))


def _handle_device_update_event(device_id: str, event):
    """处理设备更新事件
    
    设备更新时，检查关键字段是否变化，决定是否重新注册。
    关键字段：model, manufacturer, name_by_user, name
    """
    if device_id not in registered_device_ids:
        # 未注册的设备更新，按新设备处理
        _LOGGER.debug(f"Device {device_id} updated but not registered, treating as new device")
        _handle_new_device_event(device_id)
        return
    
    # 获取旧设备信息
    vd = service_router.sn_manager.get_by_device_id(device_id)
    if not vd:
        return
    
    # 从事件数据中提取设备变化信息
    changes = event.data.get('changes', {})
    
    # 检查关键字段是否变化
    # HA 的 changes 格式可能是 {field: (old_value, new_value)} 或 {field: new_value}
    key_fields = {'model', 'manufacturer', 'name_by_user', 'name'}
    changed_fields = key_fields & set(changes.keys())
    
    if not changed_fields:
        _LOGGER.debug(f"Device {device_id} updated but no key fields changed, skip re-registration")
        return
    
    _LOGGER.info(f"Device {device_id} key fields changed: {changed_fields}, re-registering")
    
    # 重新注册设备（复用原 SN）
    _register_single_device(device_id, reuse_sn=vd.sn, is_update=True)


def _handle_device_remove_event(device_id: str):
    """处理设备删除事件"""
    _LOGGER.info(f"Device removed in HA: device_id={device_id}, reporting offline to HiLink")
    
    vd = service_router.unregister_device(device_id)
    if vd is not None:
        registered_device_ids.discard(device_id)
        _remove_bridge_device_entry(vd.sn)
        _LOGGER.info(f"Device {device_id} (sn={vd.sn}) reported offline and cleaned up")
    else:
        _LOGGER.debug(f"Device {device_id} was not registered in HiLink, skip offline report")


# ---------------------------------------------------------------------------
# HA 设备注册表管理与禁用/启用
# ---------------------------------------------------------------------------

def _create_bridge_device_entry(vd, name: str, model: str, manufacturer: str):
    """在 HA 设备注册表中为桥接设备创建条目

    使设备显示在集成页面，用户可通过 HA UI 的设备设置齿轮菜单
    禁用/启用设备（利用 HA 原生 disabled_by 机制）。

    此函数可能从后台线程（C 回调）调用，因此通过 call_soon_threadsafe
    将实际工作调度到事件循环中执行，确保 dev_reg.async_get_or_create
    和 async_track_device_registry_updated_event 在正确的线程中运行。

    Args:
        vd: VirtualDevice
        name: 设备名称
        model: 设备型号
        manufacturer: 设备制造商
    """
    if ghass is None:
        return

    if not name:
        name = vd.product.name or vd.product.pid or "Bridge Device"

    ghass.loop.call_soon_threadsafe(
        _create_bridge_device_entry_async, vd, name, model, manufacturer
    )


def _create_bridge_device_entry_async(vd, name: str, model: str, manufacturer: str, clear_disabled: bool = False):
    """在事件循环中创建 HA 设备注册表条目（由 _create_bridge_device_entry 调度）

    Args:
        vd: VirtualDevice
        name: 设备名称
        model: 设备型号
        manufacturer: 设备制造商
        clear_disabled: 是否清除残留的 disabled_by 状态（仅在设备管理页重新勾选时使用）
    """
    if ghass is None:
        return

    try:
        dev_reg = dr.async_get(ghass)

        # 查找当前 config entry
        entries = ghass.config_entries.async_entries(DOMAIN)
        entry_id = entries[0].entry_id if entries else None
        if entry_id is None:
            _LOGGER.warning("_create_bridge_device_entry_async: no config entry found")
            return

        identifier = (DOMAIN, entry_id, vd.sn)
        device_entry = dev_reg.async_get_or_create(
            config_entry_id=entry_id,
            identifiers={identifier},
            name=name,
            model=model or vd.product.pid,
            manufacturer=manufacturer,
        )

        if clear_disabled and device_entry.disabled_by is not None:
            dev_reg.async_update_device(
                device_entry.id, disabled_by=None
            )
            _LOGGER.info(f"Cleared residual disabled_by for sn={vd.sn}")
            device_entry = dev_reg.async_get(device_entry.id)
        elif device_entry.disabled_by is not None:
            _disabled_device_sns.add(vd.sn)
            vd.online = False
            if service_router is not None:
                service_router.register_device_to_hilink(vd.sn, 0)
            _LOGGER.info(f"Restored disabled state for sn={vd.sn}")

        if device_entry.id not in _cancel_device_registry_listeners:
            from homeassistant.helpers.event import async_track_device_registry_updated_event
            cancel = async_track_device_registry_updated_event(
                ghass,
                device_entry.id,
                _on_device_registry_updated,
            )
            _cancel_device_registry_listeners[device_entry.id] = cancel
            _LOGGER.info(f"Created device registry entry for sn={vd.sn}, name={name}, device_id={device_entry.id}")

    except Exception as e:
        _LOGGER.error(f"_create_bridge_device_entry_async failed for sn={vd.sn}: {e}")


def _remove_bridge_device_entry(sn: str):
    """从 HA 设备注册表中移除桥接设备条目

    此函数可能从后台线程调用，通过 call_soon_threadsafe 调度到事件循环。

    Args:
        sn: 设备 SN
    """
    if ghass is None:
        return

    ghass.loop.call_soon_threadsafe(_remove_bridge_device_entry_async, sn)


def _remove_bridge_device_entry_async(sn: str):
    """在事件循环中移除桥接设备条目"""
    if ghass is None:
        return

    try:
        dev_reg = dr.async_get(ghass)

        # 通过 identifiers 查找设备
        entries = ghass.config_entries.async_entries(DOMAIN)
        entry_id = entries[0].entry_id if entries else None
        if entry_id is None:
            return

        identifier = (DOMAIN, entry_id, sn)
        device_entry = dev_reg.async_get_device(identifiers={identifier})
        if device_entry is not None:
            cancel = _cancel_device_registry_listeners.pop(device_entry.id, None)
            if cancel is not None and callable(cancel):
                cancel()
            dev_reg.async_remove_device(device_entry.id)
            _LOGGER.info(f"Removed device registry entry for sn={sn}")

        _disabled_device_sns.discard(sn)
    except Exception as e:
        _LOGGER.error(f"_remove_bridge_device_entry_async failed for sn={sn}: {e}")


def _on_device_registry_updated(event):
    """处理 HA 设备注册表更新事件

    当用户在 HA UI 上禁用/启用设备时，HA 会触发此事件。
    我们检查 disabled_by 字段的变化，相应地暂停/恢复设备的桥接。

    注意：不使用 changes['disabled_by'] 的值来判断禁用/启用，
    因为该值可能是旧值。直接从 device_entry.disabled_by 读取当前值。
    """
    if not bridge_work:
        return

    if service_router is None:
        return

    data = event.data
    action = data.get('action') if isinstance(data, dict) else getattr(data, 'action', None)
    device_id = data.get('device_id') if isinstance(data, dict) else getattr(data, 'device_id', None)

    if action != 'update' or not device_id:
        return

    changes = data.get('changes', {}) if isinstance(data, dict) else getattr(data, 'changes', {})
    if 'disabled_by' not in changes:
        return

    if ghass is None:
        return

    dev_reg = dr.async_get(ghass)
    device_entry = dev_reg.async_get(device_id)
    if device_entry is None:
        return

    # 从 identifiers 中提取 SN
    entries = ghass.config_entries.async_entries(DOMAIN)
    entry_id = entries[0].entry_id if entries else None
    if entry_id is None:
        return

    sn = None
    for ident in device_entry.identifiers:
        if len(ident) == 3 and ident[0] == DOMAIN and ident[1] == entry_id:
            sn = ident[2]
            break

    if sn is None:
        return

    vd = service_router.sn_manager.get_by_sn(sn)
    if vd is None:
        return

    if device_entry.disabled_by is not None:
        _disabled_device_sns.add(sn)
        vd.online = False
        service_router.register_device_to_hilink(sn, 0)
        _LOGGER.info(f"Device disabled by user in HA UI: sn={sn}, disabled_by={device_entry.disabled_by}")
    else:
        _disabled_device_sns.discard(sn)
        vd.online = True
        service_router.register_device_to_hilink(sn, 1)
        # 同步当前状态
        service_router.sync_device_state(vd)
        _LOGGER.info(f"Device enabled by user in HA UI: sn={sn}")


def _is_device_disabled(sn: str) -> bool:
    """检查设备是否被禁用（用户在 HA UI 上禁用）"""
    return sn in _disabled_device_sns


def _cleanup_all_device_entries():
    """清理所有桥接设备的 HA 设备注册表条目（用于集成卸载/删除）

    此函数可能从后台线程调用，通过 call_soon_threadsafe 调度到事件循环。
    """
    if ghass is None:
        return

    ghass.loop.call_soon_threadsafe(_cleanup_all_device_entries_async)


def _cleanup_all_device_entries_async():
    """在事件循环中清理所有桥接设备条目"""
    if ghass is None:
        return

    dev_reg = dr.async_get(ghass)
    entries = ghass.config_entries.async_entries(DOMAIN)
    entry_id = entries[0].entry_id if entries else None
    if entry_id is None:
        return

    # 取消所有监听器
    for cancel in _cancel_device_registry_listeners.values():
        if cancel is not None and callable(cancel):
            cancel()
    _cancel_device_registry_listeners.clear()

    # 移除所有属于此 config entry 的设备
    for device in dev_reg.devices:
        if device.config_entry_id == entry_id:
            dev_reg.async_remove_device(device.id)

    _disabled_device_sns.clear()
    _LOGGER.info("All bridge device entries cleaned up")


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def _get_pid_index(pid: str) -> int:
    """查询 PID 在 C 侧 map_prodIds 数组中的索引

    C 侧的 map_prodIds 数组：
    index 0 -> "001"
    index 1 -> "002"
    index 2 -> "003"
    index 3 -> "004"
    index 4 -> "005"
    index 5 -> "006"
    index 6 -> "007"
    index 7 -> "008"

    此映射需要与 C 侧保持同步。后续可以通过自动生成来保证一致性。
    """
    pid_index_map = {
        "001": 0,
        "002": 1,
        "003": 2,
        "004": 3,
        "005": 4,
        "006": 5,
        "007": 6,
        "008": 7,
    }
    return pid_index_map.get(pid, -1)


def _save_device_id(device_id: str):
    """持久化 device_id

    使用 hass.loop 的 executor 在后台线程执行文件写入，
    避免在事件循环中执行阻塞 I/O。
    """
    if device_id not in saved_device_ids:
        saved_device_ids.add(device_id)
        if ghass is not None:
            ghass.loop.run_in_executor(None, _write_device_id_to_file, device_id)
        elif saved_device_file:
            with open(saved_device_file, "a") as f:
                f.write(device_id + '\n')


def _write_device_id_to_file(device_id: str):
    """在后台线程中执行文件写入"""
    try:
        if not saved_device_file:
            _LOGGER.warning("saved_device_file is not set, cannot persist device_id")
            return
        with open(saved_device_file, "a") as f:
            f.write(device_id + '\n')
    except Exception as e:
        _LOGGER.error(f"Failed to save device_id {device_id}: {e}")


def _add_excluded_device(sn: str):
    """添加排除设备并持久化"""
    if sn not in _excluded_device_sns:
        _excluded_device_sns.add(sn)
        if ghass is not None:
            ghass.loop.run_in_executor(None, _write_excluded_device_to_file, sn)
        elif excluded_devices_file:
            with open(excluded_devices_file, "a") as f:
                f.write(sn + '\n')


def _write_excluded_device_to_file(sn: str):
    """在后台线程中写入排除设备"""
    try:
        if not excluded_devices_file:
            return
        with open(excluded_devices_file, "a") as f:
            f.write(sn + '\n')
    except Exception as e:
        _LOGGER.error(f"Failed to save excluded device {sn}: {e}")


def _remove_excluded_device(sn: str):
    """移除排除设备并持久化"""
    if sn in _excluded_device_sns:
        _excluded_device_sns.discard(sn)
        if ghass is not None:
            ghass.loop.run_in_executor(None, _rewrite_excluded_devices_file)
        elif excluded_devices_file:
            _rewrite_excluded_devices_file()


def _rewrite_excluded_devices_file():
    """重写排除设备文件（在后台线程中执行）"""
    try:
        if not excluded_devices_file:
            return
        with open(excluded_devices_file, "w") as f:
            for sn in _excluded_device_sns:
                f.write(sn + '\n')
    except Exception as e:
        _LOGGER.error(f"Failed to rewrite excluded devices file: {e}")


def _get_whitelist_file():
    """获取白名单文件路径（未初始化时从 ghass 推导）"""
    global _entity_whitelist_file
    if _entity_whitelist_file is None and ghass is not None:
        _entity_whitelist_file = ghass.config.path(
            '.storage', 'hwhomebridge', 'config', ENTITY_WHITELIST_FILE)
    return _entity_whitelist_file


def _load_entity_whitelist():
    """从持久化文件加载实体白名单（幂等，每次进程只加载一次）"""
    global _whitelist_loaded
    if _whitelist_loaded:
        return
    _whitelist_loaded = True

    path = _get_whitelist_file()
    if not path or not os.path.exists(path):
        _LOGGER.info("Entity whitelist file not found, starting with empty whitelist")
        return

    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        entities = data.get("entities", []) if isinstance(data, dict) else data
        for entity_id in entities or []:
            if isinstance(entity_id, str) and entity_id:
                _entity_whitelist.add(entity_id)
        _LOGGER.info(f"Loaded {len(_entity_whitelist)} whitelist entities")
    except (json.JSONDecodeError, OSError) as e:
        _LOGGER.error(f"Failed to load entity whitelist: {e}")


def _write_entity_whitelist_file():
    """在后台线程中写入白名单文件"""
    try:
        path = _get_whitelist_file()
        if not path:
            _LOGGER.warning("Whitelist file path not set, cannot persist entity whitelist")
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({"entities": sorted(_entity_whitelist)}, f,
                      ensure_ascii=False, indent=2)
    except OSError as e:
        _LOGGER.error(f"Failed to save entity whitelist: {e}")


def _save_entity_whitelist():
    """持久化白名单（事件循环线程调用，实际写入放 executor）"""
    if ghass is not None:
        ghass.loop.run_in_executor(None, _write_entity_whitelist_file)
    else:
        _write_entity_whitelist_file()


def _add_whitelist_entity(entity_id: str) -> bool:
    """添加白名单实体并立即注册为独立华为设备（配置界面调用）

    Args:
        entity_id: HA entity ID

    Returns:
        True 表示注册成功
    """
    if not entity_id:
        return False
    if entity_id not in _entity_whitelist:
        _entity_whitelist.add(entity_id)
        _save_entity_whitelist()
        _LOGGER.info(f"Entity added to whitelist: {entity_id}")

    # 幂等注册：内部通过 registered_device_ids 去重
    return _register_single_entity_device(entity_id)


def _remove_whitelist_entity(entity_id: str):
    """从白名单移除实体并注销对应的实体级华为设备（配置界面调用）

    同时兼容清理 entity_keyword 适配器注册的实体级设备。
    """
    if entity_id in _entity_whitelist:
        _entity_whitelist.discard(entity_id)
        _save_entity_whitelist()
        _LOGGER.info(f"Entity removed from whitelist: {entity_id}")
    _remove_entity_device(entity_id)


def _load_or_create_ac(device_ac_file: str) -> bytes:
    """加载或创建 A_C（48字节随机字符串）

    优先从 device_ac 文件读取已保存的 ac，避免每次启动重新生成。
    如果文件不存在，则生成新的 ac 并保存到文件供下次使用。

    Args:
        device_ac_file: device_ac 文件路径

    Returns:
        48 字节的 ac 数据
    """
    if os.path.exists(device_ac_file):
        try:
            with open(device_ac_file, 'rb') as f:
                ac = f.read()
            if len(ac) != 48:
                _LOGGER.warning(f"device_ac file has invalid ac length {len(ac)}, regenerating")
                ac = os.urandom(48)
                _save_ac_to_file(device_ac_file, ac)
            else:
                _LOGGER.info("Loaded AC from device_ac file")
            return ac
        except Exception as e:
            _LOGGER.error(f"Failed to load AC from device_ac file: {e}, regenerating")
            ac = os.urandom(48)
            _save_ac_to_file(device_ac_file, ac)
            return ac
    else:
        ac = os.urandom(48)
        _save_ac_to_file(device_ac_file, ac)
        _LOGGER.info("Generated new AC and saved to device_ac file")
        return ac


def _save_ac_to_file(device_ac_file: str, ac: bytes):
    """保存 ac 到 device_ac 文件"""
    try:
        os.makedirs(os.path.dirname(device_ac_file), exist_ok=True)
        with open(device_ac_file, 'wb') as f:
            f.write(ac)
    except Exception as e:
        _LOGGER.error(f"Failed to save AC to device_ac file: {e}")


def get_network_info() -> dict[str, str]:
    """获取本机网络接口信息"""
    interfaces = psutil.net_if_addrs()
    results: dict[str, str] = {}
    for name, addresses in interfaces.items():
        if name == 'hassio' or name.startswith('docker'):
            continue
        for address in addresses:
            if (
                address.family != socket.AF_INET
                or not address.address
                or not address.netmask
            ):
                continue
            if address.address == '127.0.0.1':
                continue
            results[name] = address.address
    return results
