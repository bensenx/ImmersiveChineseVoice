import os
import struct
import subprocess
import logging
import shutil
import concurrent.futures
import argparse
from pathlib import Path

# 配置
# 使用当前脚本所在目录作为项目根目录
PROJECT_ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
SOURCE_SOUND_DIR = OUTPUT_DIR / "sound"
COMPRESSED_DIR = OUTPUT_DIR / "Compressed"
TARGET_SOUND_DIR = COMPRESSED_DIR / "sound"
FINAL_ARCHIVE = OUTPUT_DIR / "ImmersiveChineseVoicePack_Final.7z"

# BmlFuzEncode 路径
BML_FUZ_ENCODE = PROJECT_ROOT / r"YakitoriAudioConverter\BmlFuzTools_1.0.0.0\BmlFuzEncode.exe"
# xWMAEncode 路径 (Yakitori 自带)
XWMA_ENCODE = PROJECT_ROOT / r"YakitoriAudioConverter\xWMAEncode.exe"
# 7-Zip 路径: 优先查找项目内置，否则查找系统安装
SEVEN_ZIP_LOCAL = PROJECT_ROOT / r"Tools\7-Zip\7z.exe"
SEVEN_ZIP_SYSTEM = Path(r"C:\Program Files\7-Zip\7z.exe")
SEVEN_ZIP_EXE = SEVEN_ZIP_LOCAL if SEVEN_ZIP_LOCAL.exists() else SEVEN_ZIP_SYSTEM 

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def compress_folder(source_dir, output_archive):
    logger.info(f"正在压缩文件夹: {source_dir} -> {output_archive}")
    
    if SEVEN_ZIP_EXE.exists() and output_archive.endswith('.7z'):
        cmd = [
            str(SEVEN_ZIP_EXE), 'a', '-t7z', '-mx=9',
            str(output_archive),
            str(source_dir) + r"\*" 
        ]
        subprocess.run(cmd, check=True)
    else:
        archive_name = str(Path(output_archive).with_suffix('')) 
        shutil.make_archive(archive_name, 'zip', source_dir)
        if output_archive.endswith('.7z'):
             logger.warning("找不到 7-Zip，已回退到 .zip 格式")

def pack_fuz_python(output_path: Path, xwm_path: Path, lip_path: Path | None = None) -> bool:
    """Mux XWM + optional LIP directly into Skyrim's FUZE v1 binary container in pure Python.

    Identical byte layout to BmlFuzEncode.exe (`b'FUZE'` + uint32(1) + uint32(lip_size)
    + lip_bytes + xwm_bytes) without spawning a Windows subprocess per file.
    """
    lip_bytes = b""
    if lip_path is not None and Path(lip_path).is_file():
        lip_bytes = Path(lip_path).read_bytes()
    xwm_bytes = Path(xwm_path).read_bytes()
    if not xwm_bytes:
        return False
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    header = struct.pack("<4sII", b"FUZE", 1, len(lip_bytes))
    with out_p.open("wb") as f:
        f.write(header)
        if lip_bytes:
            f.write(lip_bytes)
        f.write(xwm_bytes)
    return True


def process_single_file(wav_path, output_path, lip_path, mode='fuz'):
    """
    处理单个文件
    模式 'fuz': WAV -> XWM -> FUZ (打包模式)
    模式 'xwm': WAV -> XWM (分离模式，XWM 和 LIP 分开)
    """
    wav_path = Path(wav_path)
    output_path = Path(output_path)
    lip_path = Path(lip_path) if lip_path is not None else wav_path.with_suffix('.lip')
    temp_xwm = wav_path.with_suffix('.xwm')

    try:
        # 1. WAV -> XWM (使用 Yakitori 自带的 xWMAEncode)
        # 官方推荐参数: /b 48000
        cmd_xwm = [
            str(XWMA_ENCODE),
            '/b', '48000',
            str(wav_path),
            str(temp_xwm)
        ]
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(cmd_xwm, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, startupinfo=startupinfo)

        if not temp_xwm.exists():
            logger.error(f"XWM 转换失败: {wav_path}")
            return False

        if mode == 'fuz':
            # 2. XWM + LIP -> FUZ (pure-Python FUZE v1 mux — 100x faster than spawning BmlFuzEncode per clip)
            ok = pack_fuz_python(output_path, temp_xwm, lip_path if lip_path.exists() else None)
            if temp_xwm.exists():
                try: os.remove(temp_xwm)
                except OSError: pass
            return ok
        else:  # mode == 'xwm'
            # XWM 模式：复制 XWM 文件到输出目录
            output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(temp_xwm, output_path)
            # 同时复制 LIP 文件（如果存在）
            output_lip_path = output_path.with_suffix('.lip')
            if lip_path.exists():
                shutil.copy2(lip_path, output_lip_path)

        return True
        
    except subprocess.CalledProcessError as e:
        stderr_text = e.stderr.decode('utf-8', errors='replace').strip() if e.stderr else ''
        logger.error(f"处理失败 {wav_path.name}: {e}" + (f" | stderr: {stderr_text}" if stderr_text else ''))
        return False
    except Exception as e:
        logger.error(f"处理失败 {wav_path.name}: {e}")
        return False
    finally:
        # XWM 模式下，临时文件在函数中已复制，这里清理
        # FUZ 模式下，临时文件在函数中已删除
        if mode == 'xwm' and temp_xwm.exists():
            try: os.remove(temp_xwm)
            except OSError: pass

def main(pack_mode=None, plugin_filter=None, archive_name=None):
    if pack_mode is None:
        # Parse CLI args only when run standalone
        parser = argparse.ArgumentParser(description='Convert WAV files to FUZ or XWM format')
        parser.add_argument(
            '--mode',
            choices=['fuz', 'xwm'],
            default='fuz',
            help='Pack mode: fuz (WAV->XWM->FUZ) or xwm (separate XWM+LIP). Default: fuz'
        )
        parser.add_argument(
            '--plugin',
            nargs='+',
            default=None,
            help='Only pack files from these plugin directories (e.g. seranadialogueexpansion.esp)'
        )
        parser.add_argument(
            '--archive-name',
            default=None,
            help='Custom archive filename (e.g. MyMod_ChineseVoice_v1.0.7z)'
        )
        args = parser.parse_args()
        mode = args.mode
        plugin_filter = args.plugin
        archive_name = args.archive_name
    else:
        mode = pack_mode
    
    # 检查必要工具
    if not XWMA_ENCODE.exists():
        logger.error("找不到 xWMAEncode.exe")
        logger.error(f"搜索路径: {XWMA_ENCODE}")
        return
    
    if mode == 'fuz' and not BML_FUZ_ENCODE.exists():
        logger.error("FUZ 模式需要 BmlFuzEncode.exe，但找不到该文件")
        logger.error(f"搜索路径: {BML_FUZ_ENCODE}")
        return

    if not OUTPUT_DIR.exists():
        logger.error(f"找不到输出目录: {OUTPUT_DIR}")
        return
    
    # 准备输出目录
    if COMPRESSED_DIR.exists():
        shutil.rmtree(COMPRESSED_DIR)
    COMPRESSED_DIR.mkdir(parents=True, exist_ok=True)
    TARGET_SOUND_DIR.mkdir(parents=True, exist_ok=True)
    
    mode_name = "FUZ" if mode == 'fuz' else "XWM"
    logger.info(f"开始批量转换 (WAV -> {mode_name})...")
    if mode == 'xwm':
        logger.info("使用 XWM 模式：音频和口型文件将分开保存，可以避免长句子口型不同步问题")
    
    # Normalize plugin filter to lowercase for case-insensitive matching
    plugin_set = None
    if plugin_filter:
        plugin_set = {p.lower() for p in plugin_filter}
        logger.info(f"插件过滤: 仅处理 {plugin_filter}")

    tasks = []
    # 遍历 Output_CN/sound
    for root, _, files in os.walk(SOURCE_SOUND_DIR):
        for file in files:
            if file.lower().endswith('.wav'):
                wav_path = Path(root) / file

                # 插件过滤: sound/voice/<plugin_dir>/...
                if plugin_set:
                    rel_to_sound = wav_path.relative_to(SOURCE_SOUND_DIR)
                    # voice/<plugin>/<voicetype>/<file>
                    parts = rel_to_sound.parts
                    if len(parts) >= 2:
                        plugin_dir = parts[1].lower()  # parts[0]='voice', parts[1]=plugin
                    else:
                        continue
                    if plugin_dir not in plugin_set:
                        continue

                # 计算目标路径
                rel_path = wav_path.relative_to(OUTPUT_DIR)
                if mode == 'fuz':
                    target_path = COMPRESSED_DIR / rel_path.with_suffix('.fuz')
                else:  # mode == 'xwm'
                    target_path = COMPRESSED_DIR / rel_path.with_suffix('.xwm')
                target_path.parent.mkdir(parents=True, exist_ok=True)

                lip_path = wav_path.with_suffix('.lip')

                tasks.append((wav_path, target_path, lip_path))
    
    total_files = len(tasks)
    # 使用 CPU 核心数作为并发线程数，通常这对于外部进程调用是最高效的
    # 如果是纯 IO，可以更多，但 xWMAEncode 是 CPU 密集型
    max_workers = os.cpu_count() or 4
    logger.info(f"找到 {total_files} 个文件，使用 {max_workers} 线程并发处理...")

    success_count = 0
    completed_count = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # 提交任务
        future_to_file = {
            executor.submit(process_single_file, wav, output, lip, mode): wav.name 
            for wav, output, lip in tasks
        }
        
        # 处理结果
        for future in concurrent.futures.as_completed(future_to_file):
            completed_count += 1
            try:
                if future.result():
                    success_count += 1
            except Exception as e:
                logger.error(f"任务执行异常: {e}")

            if completed_count % 100 == 0:
                progress = (completed_count / total_files) * 100
                logger.info(f"进度: {completed_count}/{total_files} ({progress:.1f}%)")

    logger.info(f"转换完成。成功: {success_count}/{total_files}")

    # 打包压缩
    output_archive = OUTPUT_DIR / archive_name if archive_name else FINAL_ARCHIVE
    try:
        compress_folder(COMPRESSED_DIR, str(output_archive))
        logger.info(f"最终打包完成: {output_archive}")
    except Exception as e:
        logger.error(f"压缩打包失败: {e}")

if __name__ == "__main__":
    main()
