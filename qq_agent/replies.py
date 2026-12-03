import aiohttp

from .logging import LOG, log_text



class Replies:
    def __init__(self, bot):
        self.bot = bot

    async def safe_send(self, message, text, *, intermediate=False):
        try:
            await self.bot.send(
                message,
                text=text,
            )
            LOG.info(
                "Sent chat=%s message=%s text=%s",
                message.key,
                message.identifier,
                log_text(text),
            )
        except (
            ConnectionError,
            RuntimeError,
            TimeoutError,
            aiohttp.ClientError,
        ) as error:
            LOG.warning(
                "Reply delivery failed chat=%s message=%s error=%s",
                message.key,
                message.identifier,
                log_text(error),
            )
