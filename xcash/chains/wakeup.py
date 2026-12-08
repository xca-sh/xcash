"""唤醒对应链的 chain-runner 线程（PG LISTEN/NOTIFY）。

两类事件需要链线程提前醒来：新建了待发的主动交易（要尽快派发），以及付款人刚选定了
这条链支付（空闲放慢中的链要立即恢复正常扫描间隔）。两者共用一个通道，链线程醒来后
做同一件事：补跑一次派发，并按最新忙闲重算下一轮扫描时刻，见 chains.runner。

这些事件由 web 请求、worker 任务、后台操作等不同进程产生，而链线程在 chain-runner
进程里，进程内唤醒无从谈起。NOTIFY 是 PG 原生的跨进程通知，并且天然具有
on_commit 语义：只在最外层事务提交时投递，回滚（含 savepoint 回滚）即丢弃；同一事务
内同一链的多次通知只投递一条；没有监听者时直接丢弃，不会积压。

通知只是「提前醒来」的提示：链线程的派发步骤永远按库里的任务状态工作，runner 重启
期间丢失的通知由它下一轮照常接走，因此不需要任何补偿逻辑。
"""

from django.db import connection

CHAIN_TX_CHANNEL = "xcash_chain_tx"


def send_chain_wakeup(chain_id: int) -> None:
    """向 chain_id 所在链的 chain-runner 线程发出唤醒通知。"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_notify(%s, %s)", [CHAIN_TX_CHANNEL, str(chain_id)])


def notify_chain_tx_pending(chain_id: int) -> None:
    """通知 chain_id 所在链的 chain-runner 线程有新的待发交易。

    必须在创建任务的同一事务内调用，才能保证链线程醒来查库时一定看得到新任务。
    """
    send_chain_wakeup(chain_id)


def notify_chain_awaiting_payment(chain_id: int) -> None:
    """通知 chain_id 所在链的 chain-runner 线程：有付款人刚选定这条链支付。

    必须在写入支付指引的同一事务内调用，链线程醒来时才一定看得到这笔待支付账单。
    """
    send_chain_wakeup(chain_id)
