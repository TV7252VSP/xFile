#!/usr/bin/env python3
"""xFile 配置向导：交互生成 config.json。"""
import json, pathlib
def ask(prompt, default):
    v=input(f"{prompt} [{default}]: ").strip()
    return v or default
def main():
    print("xFile 配置向导（直接回车用默认值）")
    cfg={
      "bind":"0.0.0.0","port":9000,"upload_dir":"/data/uploads",
      "single_file_max_mb":int(ask("单次传输最大 MiB",2048)),
      "total_capacity_gb":int(ask("最大占用空间 GB",30)),
      "retention_hours":int(ask("文件保留小时数（7天=168）",168)),
      "max_filename_length":255,
    }
    out=pathlib.Path(__file__).parent/"config"/"config.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(cfg,ensure_ascii=False,indent=2))
    print(f"已写入 {out}：{cfg}")
    print("切片大小固定 50 MiB（服务端与网页/a-Shell 客户端须一致，暂不可配置）。")
if __name__=="__main__": main()
