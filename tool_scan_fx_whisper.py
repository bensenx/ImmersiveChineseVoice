import os
import sys
import subprocess
import csv
import tempfile
import time
import argparse
import wave
import audioop
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from queue import Queue

# ================= 配置区域 =================
# 项目内的 ffmpeg 路径 (相对于项目根目录)
FFMPEG_REL_PATH = "ffmpeg/bin"

# 输入目录
INPUT_DIRS_TO_CHECK = [
    Path("Input/SkyrimVoice/sound/fx"),
    Path("Input/sound/fx")
]

OUTPUT_CSV = Path("Input/Fx_Transcriptions.csv")

# 默认配置
DEFAULT_MODEL_SIZE = "turbo" # 追求高精度，使用 turbo (large-v3 优化版)
DEFAULT_DEVICE = "cuda"  # 尝试使用 CUDA
DEFAULT_COMPUTE_TYPE = "float16" # CUDA 默认 float16
RMS_THRESHOLD = 300  # 静音阈值 (16-bit PCM, range -32768 to 32767)
# ===========================================

def setup_env():
    """配置环境：挂载 FFmpeg，尝试挂载 CUDA 库，检查 faster-whisper"""
    project_root = Path(__file__).parent.absolute()
    ffmpeg_bin = project_root / FFMPEG_REL_PATH
    
    # 1. 设置 PATH (FFmpeg)
    if ffmpeg_bin.exists():
        os.environ["PATH"] = str(ffmpeg_bin) + os.pathsep + os.environ["PATH"]
    
    # 2. 尝试挂载 index-tts 环境中的 CUDA 库 (借用已有的 Torch Lib)
    # 路径: index-tts/.venv/Lib/site-packages/torch/lib
    index_tts_torch_lib = project_root / "index-tts" / ".venv" / "Lib" / "site-packages" / "torch" / "lib"
    if index_tts_torch_lib.exists():
        # 将其添加到 PATH 最前面
        os.environ["PATH"] = str(index_tts_torch_lib) + os.pathsep + os.environ["PATH"]
        # print(f"[Debug] 已挂载 CUDA 库: {index_tts_torch_lib}")
    
    # 3. 检查依赖
    try:
        from faster_whisper import WhisperModel
        return WhisperModel
    except ImportError:
        print("\n[Error] 未找到 faster-whisper 库。")
        print("请运行: uv add faster-whisper")
        sys.exit(1)

def convert_to_wav(source_path):
    """
    将音频转换为 wav (16k, mono)。
    返回: (success, temp_path, is_silent)
    """
    fd, temp_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    
    cmd = [
        "ffmpeg", "-y", "-v", "error", 
        "-i", str(source_path), 
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", 
        str(temp_path)
    ]
    try:
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            
        subprocess.run(cmd, check=True, startupinfo=startupinfo)
        
        # 检查是否静音
        is_quiet = False
        try:
            with wave.open(temp_path, 'rb') as wf:
                # 只读前 10 秒，避免大文件读取太慢 (FX 通常很短，所以读全部也行)
                frames = wf.readframes(wf.getnframes()) 
                if len(frames) > 0:
                    rms = audioop.rms(frames, wf.getsampwidth())
                    if rms < RMS_THRESHOLD:
                        is_quiet = True
                else:
                    is_quiet = True # 空文件
        except Exception:
            pass # 读取失败就不算静音，交给 Whisper 处理

        return True, temp_path, is_quiet
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return False, None, False

def is_hallucination(text):
    """检查是否是 Whisper 常见的幻觉文本"""
    if not text:
        return True, "Empty"
    
    text_lower = text.lower().strip()
    
    # 极短文本过滤 (针对 FX)
    if len(text_lower) < 2: 
        return True, "Too_Short"
    
    blacklist = [
        "subtitle by", "amara.org", "thank you", "thanks for watching",
        "mbc", "tbs", "..."
    ]
    for b in blacklist:
        if b in text_lower:
            return True, "Blacklisted_Word"
            
    return False, None

def process_batch(model, batch_files, result_queue):
    """
    批量处理逻辑：
    1. 并行转码 (IO密集)
    2. 串行推理 (计算密集)
    """
    
    # 1. 并行转码
    ready_to_infer = [] # list of (file_path, temp_wav)
    
    with ThreadPoolExecutor(max_workers=4) as executor:
        future_to_file = {executor.submit(convert_to_wav, fp): fp for fp in batch_files}
        
        for future in as_completed(future_to_file):
            file_path = future_to_file[future]
            try:
                success, temp_wav, is_quiet = future.result()
                if success:
                    if is_quiet:
                        # 静音直接跳过，不用删 temp_wav，因为后面统一清理? 
                        # 不，这里就得记录结果并清理
                        os.remove(temp_wav)
                        # 记录静音结果 (可选，或者直接忽略)
                        # 这里我们选择不记录到CSV，或者记录为 Ignored
                        pass 
                    else:
                        ready_to_infer.append((file_path, temp_wav))
            except Exception as e:
                print(f"[Warn] 转码失败 {file_path}: {e}")

    # 2. 串行推理 (利用模型)
    # 按原始顺序排序? 不一定需要，但为了进度条好看... ready_to_infer 顺序是乱的
    
    for file_path, temp_wav in ready_to_infer:
        try:
            # beam_size=1 加速，temp=0 贪婪
            segments, _ = model.transcribe(
                temp_wav, 
                beam_size=5,     # 恢复为 5 以保证精度
                language="en",
                condition_on_previous_text=False # FX 彼此独立
            )
            
            text = " ".join([s.text for s in segments]).strip()
            
            is_bad, reason = is_hallucination(text)
            status = "Review_Needed"
            if is_bad:
                status = f"Auto_Filtered_{reason}"

            # 计算相对路径
            try:
                rel_path = file_path.relative_to(Path("Input"))
            except ValueError:
                rel_path = file_path

            result = {
                "RelativePath": str(rel_path).replace("\\", "/"),
                "FileName": file_path.name,
                "OriginalText": text,
                "TranslatedText": "",
                "Status": status
            }
            result_queue.put(result)
            
        except Exception as e:
            print(f"[Error] 推理失败 {file_path.name}: {e}")
        finally:
            if os.path.exists(temp_wav):
                os.remove(temp_wav)

def main():
    parser = argparse.ArgumentParser(description="FX Audio Scanner with Faster-Whisper")
    parser.add_argument("--model", default=DEFAULT_MODEL_SIZE, help="Model size (tiny, base, small, medium, large-v3, turbo)")
    parser.add_argument("--device", default=DEFAULT_DEVICE, help="Device (cpu, cuda)")
    parser.add_argument("--compute_type", default=DEFAULT_COMPUTE_TYPE, help="Compute type (int8, float16, float32)")
    args = parser.parse_args()

    WhisperModel = setup_env()
    
    # 确定输入目录
    input_dir = None
    for d in INPUT_DIRS_TO_CHECK:
        if d.exists():
            input_dir = d
            break
            
    if not input_dir:
        print(f"[Error] 找不到输入目录")
        return

    print(f"[Info] 模型: {args.model} | 设备: {args.device} | 计算类型: {args.compute_type}")
    
    start_time = time.time()
    
    try:
        model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type)
    except Exception as e:
        print(f"[Error] 模型加载失败: {e}")
        if args.device == "cuda":
            print("尝试回退到 CPU (int8)...")
            try:
                model = WhisperModel(args.model, device="cpu", compute_type="int8")
            except Exception as e2:
                 print(f"[Fatal] CPU 回退也失败: {e2}")
                 return
        else:
            return

    # 扫描文件
    exts = {'.wav', '.mp3', '.xwm'} 
    files = list(input_dir.rglob("*"))
    audio_files = [f for f in files if f.suffix.lower() in exts]
    total = len(audio_files)
    
    print(f"[Info] 找到 {total} 个音频文件，开始处理...")
    
    results = []
    result_queue = Queue()
    
    # 分批处理
    BATCH_SIZE = 10 
    # 虽然 inference 是串行的，但分批可以让 转码 和 推理 交替进行?
    # 不，最好的方式是：一个线程一直在转码 (Producer)，主线程一直在推理 (Consumer)
    # 但为了代码简单，我们采用 Batch 模式：转码 10 个 -> 推理 10 个 -> 循环
    # 这样可以利用 ThreadPool 并行转码 10 个
    
    processed_count = 0
    
    for i in range(0, total, BATCH_SIZE):
        batch = audio_files[i : i + BATCH_SIZE]
        process_batch(model, batch, result_queue)
        
        # 收集结果
        while not result_queue.empty():
            results.append(result_queue.get())
            
        processed_count += len(batch)
        print(f"\r进度: {processed_count}/{total} | 已识别: {len(results)}", end="", flush=True)

    duration = time.time() - start_time
    print(f"\n\n[Success] 完成！耗时: {duration:.2f}秒 (平均 {duration/total if total else 0:.2f}s/个)")
    
    # 保存结果
    if results:
        with open(OUTPUT_CSV, 'w', newline='', encoding='utf-8-sig') as f:
            fieldnames = ["RelativePath", "FileName", "OriginalText", "TranslatedText", "Status"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(results)
        print(f"已生成: {OUTPUT_CSV}")
    else:
        print("没有生成有效结果 (可能全是静音或被过滤)。")

if __name__ == "__main__":
    main()
