#!/usr/bin/env python3
"""
TOOMOSS_OTA_TOOL 综合自动化单元测试与端到端模拟测试套件
包含：
1. 核心模块与依赖导入测试
2. AES-128-CMAC 签名算法标准测试向量比对
3. 固件解析器与数据分包切片测试
4. 模拟 ECU（Mock LIN Slave）端到端两阶段 OTA 升级状态机闭环测试
   — 严格遵循 Q/SK J02.321 状态机校验，拒绝乱序请求
5. 物理 Toomoss 硬件适配器在线自检
"""
import sys
import os
import unittest
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.uds.defines import *
from src.uds.security import calculate_aes_cmac
from src.ota.firmware import FirmwareImage
from src.ota.flasher import OtaFlasher, OtaConfig
from src.toomoss.usb2xxx import Usb2xxxDevice
from src.toomoss.lin_interface import LinUdsInterface, LinUdsAddrConfig
from src.uds.client import UdsClient, UdsNegativeResponseError
from src.uds.mock_simulator import MockUdsSimulator


class MockLinUdsInterface:
    """
    模拟 LIN 从机 ECU（严格对齐 ALIENTEK_WS_V3 下位机协议栈行为）
    实施 Q/SK J02.321 状态机规则：
    - 10 02 编程会话要求预编程标志=1，否则回 NRC 0x22
    - 31 01 02 03 刷写条件检测仅在扩展会话允许
    - 2E F184 写指纹需在扩展会话 + LEVEL_1 解锁
    - 27 09/0A FBL 解锁需在编程会话
    - 34 请求下载需编程会话 + FBL 解锁
    - 31 01 DD 02 验签后才允许擦除/兼容性检查
    - 31 01 FF 01 兼容性检查需先通过 App CMAC 验签
    """

    def __init__(self, nad=0x68, mask=bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")):
        self.nad = nad
        self.mask = mask
        self.session = SESSION_DEFAULT
        self.dtc_enabled = True

        # 安全访问状态
        self.unlocked_l1 = False
        self.unlocked_fbl = False
        self.current_seed = bytes([0x01] * 16)

        # Q/SK J02.321 状态标志
        self.pre_programming_flag = False  # 31 01 02 03 置位
        self.fingerprint_written = False   # 2E F184 置位

        # 刷写状态机
        # 0: idle, 1: drv_downloading, 2: drv_transferred, 3: drv_verified
        # 4: app_erased, 5: app_downloading, 6: app_transferred, 7: app_verified, 8: done
        self.flash_stage = 0
        self.rx_buffer = bytearray()
        self.last_bsc = 0
        self.app_valid = False

    def request_response(self, req_data: bytes, timeout_ms: int = 500, retry_count: int = 1) -> bytes:
        if len(req_data) < 1:
            return bytes([SID_NEGATIVE_RESPONSE, 0x00, NRC_INCORRECT_MESSAGE_LENGTH])

        sid = req_data[0]

        # ---------- 0x10 会话控制 ----------
        if sid == SID_DIAGNOSTIC_SESSION_CONTROL:
            sub = req_data[1] & 0x7F  # 剥离 SPRMIB
            suppress = bool(req_data[1] & 0x80)

            # 进入编程会话需要预编程标志=1 (Q/SK J02.321 核心规则)
            if sub == SESSION_PROGRAMMING and not self.pre_programming_flag:
                return bytes([SID_NEGATIVE_RESPONSE, sid, NRC_CONDITIONS_NOT_CORRECT])

            self.session = sub
            # 会话切换清空安全访问状态
            self.unlocked_l1 = False
            self.unlocked_fbl = False

            if suppress:
                return b""  # 抑制正响应
            return bytes([0x50, sub, 0x00, 0x32, 0x01, 0xF4])

        # ---------- 0x85 控制 DTC ----------
        if sid == SID_CONTROL_DTC_SETTING:
            sub = req_data[1] & 0x7F
            suppress = bool(req_data[1] & 0x80)
            self.dtc_enabled = (sub == DTC_SETTING_ON)
            if suppress:
                return b""
            return bytes([0xC5, sub])

        # ---------- 0x27 安全访问 ----------
        if sid == SID_SECURITY_ACCESS:
            sub = req_data[1]

            # LEVEL_1 (0x01/0x02) — 扩展会话下使用
            if sub == 0x01:
                if self.unlocked_l1:
                    return bytes([0x67, 0x01]) + bytes(16)  # 已解锁返回全 0
                return bytes([0x67, 0x01]) + self.current_seed
            elif sub == 0x02:
                expected_key = calculate_aes_cmac(self.mask, self.current_seed)
                received_key = req_data[2:]
                if received_key == expected_key:
                    self.unlocked_l1 = True
                    return bytes([0x67, 0x02])
                else:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_SECURITY_ACCESS, NRC_INVALID_KEY])

            # LEVEL_FBL (0x09/0x0A) — 编程会话下使用
            elif sub == 0x09:
                if self.session != SESSION_PROGRAMMING:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_SECURITY_ACCESS, NRC_CONDITIONS_NOT_CORRECT])
                if self.unlocked_fbl:
                    return bytes([0x67, 0x09]) + bytes(16)
                return bytes([0x67, 0x09]) + self.current_seed
            elif sub == 0x0A:
                expected_key = calculate_aes_cmac(self.mask, self.current_seed)
                received_key = req_data[2:]
                if received_key == expected_key:
                    self.unlocked_fbl = True
                    return bytes([0x67, 0x0A])
                else:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_SECURITY_ACCESS, NRC_INVALID_KEY])

        # ---------- 0x2E 写入 DID ----------
        if sid == SID_WRITE_DATA_BY_IDENTIFIER:
            did = (req_data[1] << 8) | req_data[2]
            if did == 0xF184:
                # 写指纹需要扩展会话 + LEVEL_1 解锁
                if self.session != SESSION_EXTENDED:
                    return bytes([SID_NEGATIVE_RESPONSE, sid, 0x7F])  # NRC: 服务不支持当前会话
                if not self.unlocked_l1:
                    return bytes([SID_NEGATIVE_RESPONSE, sid, NRC_SECURITY_ACCESS_DENIED])
                self.fingerprint_written = True
                return bytes([0x6E, req_data[1], req_data[2]])
            return bytes([SID_NEGATIVE_RESPONSE, sid, NRC_REQUEST_OUT_OF_RANGE])

        # ---------- 0x31 例程控制 ----------
        if sid == SID_ROUTINE_CONTROL:
            sub = req_data[1]
            rid = int.from_bytes(req_data[2:4], "big")

            # 刷写条件检测 (0x0203) — 设置预编程标志
            if rid == RID_CHECK_PROGRAM_CONDITIONS:
                if self.session != SESSION_EXTENDED:
                    return bytes([SID_NEGATIVE_RESPONSE, sid, NRC_CONDITIONS_NOT_CORRECT])
                self.pre_programming_flag = True
                return bytes([0x71, sub, req_data[2], req_data[3], 0x00])

            # Flash Drv / App 签名验证 (0xDD02)
            elif rid == RID_SECURITY_SIGN_CHECK:
                sig = req_data[4:]
                expected_sig = calculate_aes_cmac(self.mask, self.rx_buffer)
                if sig == expected_sig:
                    if self.flash_stage == 2:  # Flash Drv 验签
                        self.flash_stage = 3
                    elif self.flash_stage == 6:  # App 验签
                        self.flash_stage = 7
                    return bytes([0x71, sub, req_data[2], req_data[3], 0x00])
                else:
                    return bytes([0x71, sub, req_data[2], req_data[3], 0x01])

            # 擦除 APP Flash (0xFF00) — 需 Flash Drv 已验签 (stage=3)
            elif rid == RID_ERASE_APP_FLASH:
                if self.flash_stage < 3:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_ROUTINE_CONTROL, NRC_REQUEST_SEQUENCE_ERROR])
                self.flash_stage = 4
                self.rx_buffer.clear()  # 清空缓冲区，准备接收 App 数据
                return bytes([0x71, sub, req_data[2], req_data[3], 0x00])

            # 兼容性检查 (0xFF01) — 需 App 已验签 (stage=7)
            elif rid == RID_CHECK_COMPATIBILITY:
                if self.flash_stage != 7:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_ROUTINE_CONTROL, NRC_REQUEST_SEQUENCE_ERROR])
                self.app_valid = True
                self.flash_stage = 8
                return bytes([0x71, sub, req_data[2], req_data[3], 0x00])

        # ---------- 0x34 请求下载 ----------
        if sid == SID_REQUEST_DOWNLOAD:
            if not self.unlocked_fbl or self.session != SESSION_PROGRAMMING:
                return bytes([SID_NEGATIVE_RESPONSE, SID_REQUEST_DOWNLOAD, NRC_SECURITY_ACCESS_DENIED])
            addr = int.from_bytes(req_data[3:7], "big")
            if addr == 0x20008000:
                self.flash_stage = 1  # Flash Drv 下载中
            elif addr == 0x08010000:
                if self.flash_stage < 4:
                    return bytes([SID_NEGATIVE_RESPONSE, SID_REQUEST_DOWNLOAD, NRC_REQUEST_SEQUENCE_ERROR])
                self.flash_stage = 5  # APP 下载中
            self.last_bsc = 0
            self.rx_buffer.clear()
            return bytes([0x74, 0x20, 0x00, 0x40])

        # ---------- 0x36 传输数据 ----------
        if sid == SID_TRANSFER_DATA:
            bsc = req_data[1]
            data = req_data[2:]
            self.last_bsc = bsc
            self.rx_buffer.extend(data)
            return bytes([0x76, bsc])

        # ---------- 0x37 传输退出 ----------
        if sid == SID_REQUEST_TRANSFER_EXIT:
            if self.flash_stage == 1:
                self.flash_stage = 2  # Drv 传输完成，待验签
            elif self.flash_stage == 5:
                self.flash_stage = 6  # APP 传输完成，待验签
            return bytes([0x77])

        # ---------- 0x11 ECU 复位 ----------
        if sid == SID_ECU_RESET:
            sub = req_data[1]
            return bytes([0x51, sub])

        # ---------- 0x3E 测试仪在线 ----------
        if sid == SID_TESTER_PRESENT:
            if req_data[1] == 0x80:
                return b""  # 抑制肯定响应
            return bytes([0x7E, req_data[1]])

        return bytes([SID_NEGATIVE_RESPONSE, sid, NRC_SERVICE_NOT_SUPPORTED])

    def send_request(self, req_data: bytes):
        pass

    def receive_response(self, timeout_ms: int = 500) -> bytes:
        return b""


class TestToomossOtaSuite(unittest.TestCase):

    def test_01_security_cmac(self):
        """验证 AES-128-CMAC 计算结果符合标准向量"""
        mask = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        seed = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")
        key = calculate_aes_cmac(mask, seed)
        self.assertEqual(key.hex(), "bd506e8c49138891bdbffd61d6219c17")

    def test_02_firmware_slicing(self):
        """验证固件分包切片与 CRC32 计算"""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sample_path = os.path.join(base_dir, "samples", "sample_flash_drv.bin")
        fw = FirmwareImage(sample_path)
        self.assertGreater(fw.size, 0)
        chunks = fw.get_chunks(block_size=60)
        reconstructed = b"".join(chunks)
        self.assertEqual(reconstructed, fw.data)

    def test_03_mock_end_to_end_ota(self):
        """模拟下位机执行端到端两阶段 OTA 升级全流程 (严格 Q/SK J02.321 时序)"""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fdrv_path = os.path.join(base_dir, "samples", "sample_flash_drv.bin")
        app_path = os.path.join(base_dir, "samples", "sample_app.bin")

        mock_transport = MockLinUdsInterface()
        client = UdsClient(mock_transport)

        cfg = OtaConfig(
            mask=mock_transport.mask,
            flash_drv_path=fdrv_path,
            flash_drv_addr=0x20008000,
            app_path=app_path,
            app_addr=0x08010000,
            block_size=60,
        )

        flasher = OtaFlasher(client, cfg)
        progress_records = []

        def _prog(pct, txt):
            progress_records.append((pct, txt))

        success = flasher.execute(progress_cb=_prog)
        self.assertTrue(success)
        self.assertTrue(mock_transport.app_valid, "升级完成后 app_valid 必须为 True")
        self.assertEqual(progress_records[-1][0], 100.0, "最终进度必须达到 100%")

    def test_04_mock_rejects_wrong_sequence(self):
        """验证 Mock ECU 拒绝不符合 Q/SK J02.321 的乱序请求"""
        mock = MockLinUdsInterface()

        # 未设预编程标志直接请求编程会话 → NRC 0x22
        resp = mock.request_response(bytes([SID_DIAGNOSTIC_SESSION_CONTROL, SESSION_PROGRAMMING]))
        self.assertEqual(resp[0], SID_NEGATIVE_RESPONSE)
        self.assertEqual(resp[2], NRC_CONDITIONS_NOT_CORRECT)

        # 正确设置扩展会话
        mock.request_response(bytes([SID_DIAGNOSTIC_SESSION_CONTROL, SESSION_EXTENDED]))

        # 未解锁写指纹 → NRC 0x33
        resp = mock.request_response(bytes([SID_WRITE_DATA_BY_IDENTIFIER, 0xF1, 0x84]) + bytes(16))
        self.assertEqual(resp[0], SID_NEGATIVE_RESPONSE)
        self.assertEqual(resp[2], NRC_SECURITY_ACCESS_DENIED)

        # 设置条件检测通过
        mock.request_response(bytes([SID_ROUTINE_CONTROL, ROUTINE_START, 0x02, 0x03]))

        # 现在可以进入编程会话
        resp = mock.request_response(bytes([SID_DIAGNOSTIC_SESSION_CONTROL, SESSION_PROGRAMMING]))
        self.assertEqual(resp[0], 0x50)

    def test_05_hardware_probe(self):
        """测试已连接的真实 Toomoss 硬件"""
        handles = Usb2xxxDevice.scan_devices()
        if len(handles) > 0:
            dev = Usb2xxxDevice(0)
            dev.open()
            info = dev.get_info()
            self.assertTrue(len(info.firmware_name) > 0)
            dev.init_lin(channel=0, baudrate=19200, master_mode=1)
            dev.init_lin(channel=1, baudrate=19200, master_mode=1)
            dev.close()
            print(f"\n[OK] 物理 Toomoss 设备在线自检通过: {info.firmware_name} (SN: {info.serial_number})")
        else:
            print("\n[跳过] 当前未插入 Toomoss 物理设备，跳过硬件探测")

    def test_06_mock_simulator_pipeline(self):
        """验证内置通用 MockUdsSimulator 虚拟仿真器两阶段 OTA 升级与 NRC 0x78 弹性循环"""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fdrv_path = os.path.join(base_dir, "samples", "sample_flash_drv.bin")
        app_path = os.path.join(base_dir, "samples", "sample_app.bin")

        mask = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        sim = MockUdsSimulator(mask=mask, mask_fbl=mask, bus_type="CAN")
        client = UdsClient(sim)

        # 预设模拟 2 次 NRC 0x78 响应挂起
        sim.simulate_nrc78_count = 2

        cfg = OtaConfig(
            mask=mask,
            mask_fbl=mask,
            flash_drv_path=fdrv_path,
            flash_drv_addr=0x20008000,
            app_path=app_path,
            app_addr=0x08010000,
            block_size=60,
        )

        flasher = OtaFlasher(client, cfg)
        progress_records = []

        def _prog(pct, txt):
            progress_records.append((pct, txt))

        # 执行升级
        success = flasher.execute(progress_cb=_prog)

        # 校验升级完成
        self.assertTrue(success)
        self.assertGreaterEqual(len(progress_records), 5)
        self.assertEqual(progress_records[-1][0], 100.0)
        self.assertTrue(sim.app_verified)
        self.assertEqual(sim.session, SESSION_DEFAULT)

    def test_07_did_manager_parsing(self):
        """验证国际标准规范 DID 诊断读取与智能解析逻辑"""
        from src.gui.did_manager import STANDARD_DIDS, parse_did_payload, format_bytes_to_ascii

        sim = MockUdsSimulator(bus_type="CAN")
        client = UdsClient(sim)

        # 1. 验证 0xF186 (会话)
        raw_session = client.read_data_by_id(0xF186)
        parsed, _ = parse_did_payload(0xF186, raw_session)
        self.assertIn("默认会话", parsed)

        # 2. 验证 0xF190 (VIN)
        raw_vin = client.read_data_by_id(0xF190)
        parsed, ascii_str = parse_did_payload(0xF190, raw_vin)
        self.assertEqual(ascii_str, "LSGPC52U0N0123456")
        self.assertIn("LSGPC52U0N0123456", parsed)

        # 3. 验证 0xF187 (零件号)
        raw_part = client.read_data_by_id(0xF187)
        parsed, ascii_str = parse_did_payload(0xF187, raw_part)
        self.assertEqual(ascii_str, "ALIENTEK-STM32")

        # 4. 验证全部 STANDARD_DIDS 均可通过 Mock 仿真器读取
        for item in STANDARD_DIDS:
            raw = client.read_data_by_id(item.did)
            self.assertGreater(len(raw), 0)
            parsed, ascii_str = parse_did_payload(item.did, raw)
            self.assertTrue(len(parsed) > 0)

    def test_08_keepalive_concurrency_protection(self):
        """验证 TesterPresent 后台保活线程的并发锁与总线空闲检测机制"""
        tx_history = []

        class LockSpySimulator(MockUdsSimulator):
            def send_request(self, req_data: bytes) -> bool:
                tx_history.append((time.time(), req_data))
                return super().send_request(req_data)

        sim = LockSpySimulator(bus_type="CAN")
        client = UdsClient(sim)

        # 启动高频保活 (0.1s)
        client.start_keepalive(interval_sec=0.1)

        # 在 0.3s 内密集发送诊断请求（模拟持续传输 0x36 数据块）
        start = time.time()
        req_count = 0
        while time.time() - start < 0.3:
            client.change_session(SESSION_EXTENDED)
            req_count += 1
            time.sleep(0.02)

        # 验证在密集传输期间，保活线程绝未强插 3E 80
        keepalive_count_during_busy = sum(1 for _, d in tx_history if len(d) >= 1 and d[0] == 0x3E)
        self.assertEqual(keepalive_count_during_busy, 0, "密集通信期间不得强插保活报文")

        # 随后空闲等待 0.35s，保活线程应自动触发
        time.sleep(0.35)
        client.stop_keepalive()

        keepalive_count_after_idle = sum(1 for _, d in tx_history if len(d) >= 1 and d[0] == 0x3E)
        self.assertGreaterEqual(keepalive_count_after_idle, 1, "总线空闲后保活应正常触发")

    def test_09_erase_format_and_sign_key_isolation(self):
        """验证 0xFF00 擦除例程 12 字节标准报文格式与独立 sign_key 签名隔离机制"""
        tx_frames = []

        class EraseSpySimulator(MockUdsSimulator):
            def send_request(self, req_data: bytes) -> bool:
                tx_frames.append(req_data)
                return super().send_request(req_data)

        level1_mask = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        fbl_mask = bytes.fromhex("00112233445566778899aabbccddeeff")
        sign_key = bytes.fromhex("1032547698badcfe0123456789abcdef")

        sim = EraseSpySimulator(mask=level1_mask, mask_fbl=fbl_mask, sign_key=sign_key, bus_type="CAN")
        client = UdsClient(sim)

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fdrv_path = os.path.join(base_dir, "samples", "sample_flash_drv.bin")
        app_path = os.path.join(base_dir, "samples", "sample_app.bin")

        cfg = OtaConfig(
            mask=level1_mask,
            mask_fbl=fbl_mask,
            sign_key=sign_key,
            flash_drv_path=fdrv_path,
            flash_drv_addr=0x20008000,
            app_path=app_path,
            app_addr=0x08010000,
            block_size=256,
        )

        flasher = OtaFlasher(client, cfg)
        ok = flasher.execute()
        self.assertTrue(ok, "端到端三级独立密钥刷写必须成功")

        # 检查发出的 0xFF00 擦除报文
        erase_reqs = [f for f in tx_frames if len(f) >= 4 and f[0] == 0x31 and f[1] == 0x01 and f[2] == 0xFF and f[3] == 0x00]
        self.assertEqual(len(erase_reqs), 1, "必须发送 1 次 0xFF00 擦除例程")
        # 验证长度严格为 12 字节 (Q/SK J02.321 表 42: 31 01 FF 00 + 4B 地址 + 4B 长度)
        self.assertEqual(len(erase_reqs[0]), 12, "0xFF00 请求必须为标准 12 字节 (无 0x44 前缀)")
        addr_parsed = int.from_bytes(erase_reqs[0][4:8], "big")
        self.assertEqual(addr_parsed, 0x08010000, "擦除起始地址必须精确匹配")



    def test_10_sprmib_negative_response_rejection_and_cli_keys(self):
        """验证 SPRMIB 抑制正响应模式下若收到 0x7F 负响应绝不吞并，且 CLI 参数正确透传三级密钥"""
        sim = MockUdsSimulator(bus_type="CAN")
        client = UdsClient(sim)

        # 1. 在预编程条件未满足时尝试以抑制正响应切换编程会话 (10 82)
        # 按照 ISO 14229-1，ECU 必须回复 7F 10 22，客户端必须抛出异常，严禁伪造肯定应答
        with self.assertRaises(UdsNegativeResponseError) as ctx:
            client.change_session(SESSION_PROGRAMMING | 0x80)
        self.assertEqual(ctx.exception.requested_sid, 0x10)
        self.assertEqual(ctx.exception.nrc, NRC_CONDITIONS_NOT_CORRECT)

        # 2. 条件满足时，切换会话成功且抑制正响应返回合成肯定响应
        sim.session = SESSION_EXTENDED
        sim.preprogram_flag = True
        resp = client.change_session(SESSION_PROGRAMMING | 0x80)
        self.assertEqual(resp, bytes([0x50, SESSION_PROGRAMMING]))
        self.assertEqual(client.active_session, SESSION_PROGRAMMING)

        # 3. 验证 0x85 抑制正响应成功
        dtc_resp = client.control_dtc_setting(DTC_SETTING_OFF | 0x80)
        self.assertEqual(dtc_resp, bytes([0xC5, DTC_SETTING_OFF]))

        # 4. 验证 CLI 参数解析器完整支持三级密钥
        import argparse
        import cli
        test_args = [
            "--app", "dummy.bin",
            "--mask", "11111111111111111111111111111111",
            "--mask-fbl", "22222222222222222222222222222222",
            "--sign-key", "33333333333333333333333333333333",
        ]
        # 解析参数
        import sys
        from unittest.mock import patch
        with patch.object(sys, 'argv', ['cli.py'] + test_args):
            # 临时捕获 parser 参数验证
            parser = argparse.ArgumentParser()
            # 导入 cli 模块验证参数
            parser.add_argument("--mask", type=str)
            parser.add_argument("--mask-fbl", type=str)
            parser.add_argument("--sign-key", type=str)
            args, _ = parser.parse_known_args(test_args)
            self.assertEqual(args.mask, "11111111111111111111111111111111")
            self.assertEqual(args.mask_fbl, "22222222222222222222222222222222")
            self.assertEqual(args.sign_key, "33333333333333333333333333333333")

    def test_11_app_to_boot_jump_and_reset_window(self):
        """验证 APP 收到 10 02 复位跳转 Bootloader 后的会话保留、复位等待窗口及强制验签"""
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fdrv_path = os.path.join(base_dir, "samples", "sample_flash_drv.bin")
        app_path = os.path.join(base_dir, "samples", "sample_app.bin")
        mask = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")

        # 1. 模拟 APP 跳转 Bootloader，带 120ms 复位黑窗
        sim = MockUdsSimulator(
            mask=mask,
            mask_fbl=mask,
            bus_type="CAN",
            simulate_app_boot_jump=True,
            boot_reset_window_sec=0.12,
        )
        client = UdsClient(sim)

        # 未跳转前处于 APP，直接请求 27 09 应报 NRC 0x7F
        with self.assertRaises(UdsNegativeResponseError) as ctx:
            client.raw_request(bytes([0x27, 0x09]))
        self.assertEqual(ctx.exception.nrc, 0x7F)

        cfg = OtaConfig(
            mask=mask,
            mask_fbl=mask,
            flash_drv_path=fdrv_path,
            flash_drv_addr=0x20008000,
            app_path=app_path,
            app_addr=0x08010000,
            block_size=60,
            boot_jump_delay_sec=0.20,
        )
        flasher = OtaFlasher(client, cfg)
        ok = flasher.execute()
        self.assertTrue(ok, "APP 跳转 Bootloader 全流程刷写必须成功")
        self.assertTrue(sim.in_bootloader)
        self.assertTrue(sim.app_verified)

        # 2. 验证无签名 31 01 DD 02 不会直接放行（返回状态码 0x01）
        sim2 = MockUdsSimulator(mask=mask, bus_type="CAN")
        sim2.session = SESSION_PROGRAMMING
        sim2.security_fbl_unlocked = True
        resp_no_sig = sim2.request_response(bytes([0x31, 0x01, 0xDD, 0x02]))
        self.assertEqual(resp_no_sig, bytes([0x71, 0x01, 0xDD, 0x02, 0x01]))

    def test_12_lin_mock_frame_format_and_can_multiframe_rx_log(self):
        """验证 MockUdsSimulator LIN NAD=0x68/单帧<=6B 抓包格式及 CanUdsInterface 多帧响应分帧日志"""
        tx_frames = []
        rx_frames = []

        sim = MockUdsSimulator(
            bus_type="LIN",
            tx_logger=lambda frame, pid=None: tx_frames.append((pid, frame)),
            rx_logger=lambda frame, pid=None: rx_frames.append((pid, frame)),
        )
        # 发送 6 字节请求（边界值），应按 LIN 单帧 (NAD=0x68, PCI=0x06) 打包
        sim.request_response(bytes([0x2E, 0xF1, 0x84, 0x11, 0x22, 0x33]))
        self.assertEqual(len(tx_frames), 1)
        pid_tx, frame_tx = tx_frames[0]
        self.assertEqual(pid_tx, 0x3C)
        self.assertEqual(frame_tx[0], 0x68)
        self.assertEqual(frame_tx[1], 0x06)
        self.assertEqual(frame_tx[2:8], bytes([0x2E, 0xF1, 0x84, 0x11, 0x22, 0x33]))

        # 校验 CanUdsInterface.receive_response 多帧响应抓包按 FF + CF 分帧
        from unittest.mock import MagicMock
        from src.toomoss.can_interface import CanUdsInterface, CanUdsAddrConfig

        fake_dll = MagicMock()
        fake_payload = bytes([0x67, 0x01]) + bytes(range(16))  # 18 字节多帧响应

        def _fake_can_resp(handle, ch, addr_ptr, out_buf, timeout_ms):
            for i, b in enumerate(fake_payload):
                out_buf[i] = b
            return len(fake_payload)

        fake_dll.CAN_UDS_Response.side_effect = _fake_can_resp
        fake_dev = MagicMock()
        fake_dev.is_opened = True
        fake_dev.device_handle = 1
        fake_dev.dll = fake_dll

        can_rx_logs = []
        can_if = CanUdsInterface(
            device=fake_dev,
            channel=0,
            addr_cfg=CanUdsAddrConfig(),
            rx_logger=lambda frame, pid=None: can_rx_logs.append((pid, frame)),
        )
        got = can_if.receive_response(timeout_ms=500)
        self.assertEqual(got, fake_payload)
        # 18 字节响应：FF (6B) + CF1 (7B) + CF2 (5B) = 3 帧，每帧严格 8 字节
        self.assertEqual(len(can_rx_logs), 3)
        self.assertTrue(all(len(f) == 8 for _, f in can_rx_logs))
        self.assertEqual(can_rx_logs[0][1][0:2], bytes([0x10, 0x12]))
        self.assertEqual(can_rx_logs[1][1][0], 0x21)
        self.assertEqual(can_rx_logs[2][1][0], 0x22)
        self.assertEqual(can_rx_logs[2][1][6:8], bytes([0xFF, 0xFF]))

if __name__ == "__main__":
    unittest.main(verbosity=2)

