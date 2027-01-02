"""Transfer opaque, already encrypted streams. No files or payload logging."""
import asyncio


async def pipe(left, right):
    async def pump(reader, writer):
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()

    tasks = (asyncio.create_task(pump(left[0], right[1])),
             asyncio.create_task(pump(right[0], left[1])))
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        left[1].close()
        right[1].close()
        await asyncio.gather(*tasks, return_exceptions=True)
