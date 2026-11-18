"""
当一个任务需要等待时，让程序去推进其他任务，等结果准备好了再回来继续。

# 程序经常花时间等待网络响应、数据库结果等，这类涉及外部数据交互的操作叫 I/O 操作。

异步编程的主要价值，就是让多项操作的等待时间重叠起来。

"""
import asyncio

async def fetch(name, seconds):
    print(f"{name}：开始请求")
    await asyncio.sleep(seconds) # 当前这个请求需要等待一段时间。在此期间，允许事件循环推进其他就绪任务。
    print(f"{name}：收到结果")
    return f"{name}的数据"

async def main():
    results = await asyncio.gather(fetch("A", 2), fetch("B", 3)) # asyncio.gather(...) 会把传入的两个协程安排为任务，让它们并发推进，并等待结果全部返回。
    print(results)

async def main2():
    # A 等待的时候，事件循环有机会运行其他任务，但这段代码里 B 还没有被安排执行。
    await fetch("A", 2)
    await fetch("B", 3)

async def main3():
    task_a = asyncio.create_task(fetch("A", 2)) # 把这个协程包装成任务，交给事件循环调度。
    task_b = asyncio.create_task(fetch("B", 3))
    await task_a
    await task_b

# asyncio.run(main3())

import asyncio

async def task_a():
    print("开始查询 Qdrant")
    await asyncio.sleep(3)
    print("Qdrant 查询完成")

async def task_b():
    print("开始查询 Elasticsearch")
    await asyncio.sleep(2)
    print("Elasticsearch 查询完成")

async def main():
    await asyncio.gather(
        task_a(),
        task_b()
    )

asyncio.run(main())

print("你好")