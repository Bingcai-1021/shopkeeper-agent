from loguru import logger

# logger.info("starting")
# logger.warning("warning")
# logger.error("error")

with open("../logs/app.log", "r", encoding="utf-8") as f: #相对路径是相对于当前工作目录
    print(f.read())