from pathlib import Path
import os

print(Path(__file__))
print(Path(__file__).parents[2])
print(Path(__file__).resolve()) #代码文件的绝对路径
print(Path(__file__).resolve().parent)
print(Path.cwd()) # 表示当前进程的工作目录，通常就是你在终端中执行命令时所在的目录。