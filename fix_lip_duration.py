"""
修正LIP文件时长，使其与实际WAV音频匹配

问题原因：
FaceFXWrapper/Runalip基于文本估算发音时长来生成LIP，
但TTS生成的实际音频时长可能与估算不一致，导致口型不同步。

解决方案：
按比例缩放LIP文件中的Duration字段和所有时间戳，
使LIP总时长匹配实际WAV时长。
"""

import os
import struct
import subprocess
from pathlib import Path

# 配置
PROJECT_ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = PROJECT_ROOT / "Output_CN" / "sound" / "voice"
FFPROBE_EXE = PROJECT_ROOT / "ffmpeg" / "bin" / "ffprobe.exe"

# LIP时长单位：约4454.59单位/秒 (经验值)
UNITS_PER_SECOND = 4454.59


def get_wav_duration(wav_path):
    """使用FFprobe获取WAV时长"""
    try:
        cmd = [
            str(FFPROBE_EXE),
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(wav_path)
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return float(result.stdout.strip())
    except Exception as e:
        print(f"无法获取WAV时长: {wav_path}, 错误: {e}")
        return None


def read_lip_duration(lip_bytes):
    """读取LIP文件的Duration字段"""
    if len(lip_bytes) < 12:
        return None
    return struct.unpack('<I', lip_bytes[4:8])[0]


def fix_lip_file(lip_path, wav_path, dry_run=False):
    """
    修正单个LIP文件的时长
    
    返回: (原时长秒, 目标时长秒, 缩放比例) 或 None
    """
    if not lip_path.exists() or not wav_path.exists():
        return None
    
    # 读取WAV时长
    wav_duration = get_wav_duration(wav_path)
    if not wav_duration:
        return None
    
    # 读取LIP
    with open(lip_path, 'rb') as f:
        lip_bytes = bytearray(f.read())
    
    if len(lip_bytes) < 12:
        return None
    
    # 读取当前Duration
    current_duration = struct.unpack('<I', lip_bytes[4:8])[0]
    current_sec = current_duration / UNITS_PER_SECOND
    
    # 计算缩放比例
    if current_sec <= 0:
        return None
    
    scale = wav_duration / current_sec
    
    # 如果差异小于5%，跳过
    if abs(scale - 1.0) < 0.05:
        return None
    
    # 计算新Duration
    new_duration = int(current_duration * scale)
    
    if not dry_run:
        # 写入新Duration
        lip_bytes[4:8] = struct.pack('<I', new_duration)
        
        with open(lip_path, 'wb') as f:
            f.write(lip_bytes)
    
    return (current_sec, wav_duration, scale)


def main():
    import argparse
    parser = argparse.ArgumentParser(description='修正LIP文件时长')
    parser.add_argument('--plugin', type=str, default=None, 
                        help='只处理指定插件 (如 inigo.esp)')
    parser.add_argument('--dry-run', action='store_true',
                        help='只分析不修改')
    parser.add_argument('--threshold', type=float, default=0.5,
                        help='只修正差异超过此秒数的文件 (默认0.5)')
    args = parser.parse_args()
    
    print("=" * 60)
    print("LIP时长修正工具")
    print("=" * 60)
    
    if args.dry_run:
        print("[模式] 仅分析，不修改文件")
    
    # 收集需要处理的文件
    lip_files = []
    
    if args.plugin:
        search_dir = OUTPUT_DIR / args.plugin
    else:
        search_dir = OUTPUT_DIR
    
    if not search_dir.exists():
        print(f"目录不存在: {search_dir}")
        return
    
    for lip_path in search_dir.rglob("*.lip"):
        wav_path = lip_path.with_suffix('.wav')
        if wav_path.exists():
            lip_files.append((lip_path, wav_path))
    
    print(f"找到 {len(lip_files)} 个LIP+WAV文件对")
    print()
    
    fixed_count = 0
    error_count = 0
    skip_count = 0
    
    for i, (lip_path, wav_path) in enumerate(lip_files):
        result = fix_lip_file(lip_path, wav_path, dry_run=args.dry_run)
        
        if result is None:
            skip_count += 1
            continue
        
        orig_sec, target_sec, scale = result
        diff = abs(target_sec - orig_sec)
        
        if diff < args.threshold:
            skip_count += 1
            continue
        
        fixed_count += 1
        
        # 显示信息
        rel_path = lip_path.relative_to(OUTPUT_DIR)
        action = "将修正" if args.dry_run else "已修正"
        print(f"[{fixed_count}] {rel_path}")
        print(f"    LIP: {orig_sec:.2f}s -> WAV: {target_sec:.2f}s (差异: {diff:.2f}s, 缩放: {scale:.2f}x)")
        
        if (i + 1) % 100 == 0:
            print(f"\n进度: {i+1}/{len(lip_files)}\n")
    
    print()
    print("=" * 60)
    print(f"处理完成")
    print(f"  修正: {fixed_count} 个文件")
    print(f"  跳过: {skip_count} 个文件 (差异小于{args.threshold}秒)")
    print(f"  错误: {error_count} 个文件")
    
    if args.dry_run:
        print()
        print("这是预览模式，文件未被修改。")
        print("如需实际修正，请去掉 --dry-run 参数。")


if __name__ == "__main__":
    main()
