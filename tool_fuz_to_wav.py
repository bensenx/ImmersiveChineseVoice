import os
import sys
import struct
import subprocess
from pathlib import Path

# 项目内置 ffmpeg 路径
PROJECT_ROOT = Path(__file__).parent.absolute()
# 优先使用项目目录下的 ffmpeg/bin/ffmpeg.exe
FFMPEG_EXE = PROJECT_ROOT / "ffmpeg" / "bin" / "ffmpeg.exe"


def extract_fuz(fuz_path):
    """从 FUZ 提取音频数据 (通常是 XWM)"""
    try:
        with open(fuz_path, 'rb') as f:
            header = f.read(4)
            if header != b'FUZE':
                print(f"[Error] 不是有效的 FUZ 文件: {fuz_path.name}")
                return None
            
            f.read(4) # Version
            lip_size = struct.unpack('I', f.read(4))[0]
            f.seek(lip_size, 1) # Skip LIP data
            audio_data = f.read()
            return audio_data
    except Exception as e:
        print(f"[Error] 读取文件失败 {fuz_path.name}: {e}")
        return None

def convert_to_wav(audio_data, output_wav_path):
    """将音频数据转为 WAV"""
    # 临时保存为 xwm
    temp_xwm = output_wav_path.with_suffix(".temp.xwm")
    with open(temp_xwm, 'wb') as f:
        f.write(audio_data)
        
    # 调用 ffmpeg
    cmd = [
        str(FFMPEG_EXE), "-y", "-v", "error",
        "-i", str(temp_xwm),
        str(output_wav_path)
    ]
    
    try:
        # Windows 隐藏窗口
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            
        subprocess.run(cmd, check=True, startupinfo=startupinfo)
        return True
    except subprocess.CalledProcessError as e:
        print(f"[Error] FFmpeg 转换失败: {e}")
        return False
    finally:
        if temp_xwm.exists():
            try:
                os.remove(temp_xwm)
            except:
                pass

def main():
    if len(sys.argv) < 2:
        print("用法: 将 .fuz 文件拖拽到此脚本上，或在命令行输入文件路径。")
        input("按回车键退出...")
        return

    # 检查 ffmpeg
    if not FFMPEG_EXE.exists():
        print(f"[Error] 找不到 ffmpeg: {FFMPEG_EXE}")
        input("按回车键退出...")
        return

    count = 0
    # 处理每一个传入的文件
    for file_path_str in sys.argv[1:]:
        fuz_path = Path(file_path_str)
        
        if not fuz_path.exists():
            continue
            
        if fuz_path.suffix.lower() != '.fuz':
            # 也支持 xwm 直接转
            if fuz_path.suffix.lower() == '.xwm':
                 print(f"正在处理 XWM: {fuz_path.name} ...")
                 wav_path = fuz_path.with_suffix('.wav')
                 with open(fuz_path, 'rb') as f:
                     data = f.read()
                 if convert_to_wav(data, wav_path):
                     print(f"  -> 生成: {wav_path.name}")
                     count += 1
                 continue
            
            print(f"[Skip] 不是 fuz/xwm 文件: {fuz_path.name}")
            continue
            
        print(f"正在处理 FUZ: {fuz_path.name} ...")
        
        audio_data = extract_fuz(fuz_path)
        if audio_data:
            wav_path = fuz_path.with_suffix('.wav')
            if convert_to_wav(audio_data, wav_path):
                print(f"  -> 生成: {wav_path.name}")
                count += 1
    
    print(f"\n完成! 共转换 {count} 个文件。")
    # 稍微暂停一下以便看清结果
    if count > 0:
        pass # input("按回车键完成...")

if __name__ == "__main__":
    main()

