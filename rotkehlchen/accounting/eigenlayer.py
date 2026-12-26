"""Account for verified EigenPods without tracking them as general-purpose wallets."""

from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CPT_EIGENLAYER,
    EIGENPOD_MANAGER,
    POD_DEPLOYED,
)
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import (
    DBMultiStringFilter,
    DBNestedFilter,
    DBUntrackedWithdrawalsFilter,
)
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.types import ChainID, SupportedBlockchain
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryEventFilterQuery
    from rotkehlchen.db.history_events import DBHistoryEvents
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import ChecksumEvmAddress, TimestampMS


class _Pod(NamedTuple):
    owner: ChecksumEvmAddress
    deployed: TimestampMS


def _owned_pods(cursor: DBCursor) -> dict[str, _Pod]:
    """Require the deployment log from the manager and its original, visible history event."""
    pods: dict[str, _Pod] = {}
    for owner, timestamp, pod_topic, owner_topic in cursor.execute(
        'SELECT h.location_label, h.timestamp, p.topic, o.topic FROM chain_events_info c '
        'JOIN history_events h ON h.identifier=c.identifier '
        'JOIN blockchain_accounts a ON a.blockchain=? AND a.account=h.location_label '
        'JOIN evm_transactions t ON t.chain_id=? AND t.tx_hash=c.tx_ref '
        'AND t.timestamp*1000=h.timestamp '
        'JOIN evmtx_receipts r ON r.tx_id=t.identifier AND r.status=1 '
        'JOIN evmtx_receipt_logs l ON l.tx_id=r.tx_id AND l.address=c.address '
        'JOIN evmtx_receipt_log_topics s ON s.log=l.identifier AND s.topic_index=0 AND s.topic=? '
        'JOIN evmtx_receipt_log_topics p ON p.log=l.identifier AND p.topic_index=1 '
        'JOIN evmtx_receipt_log_topics o ON o.log=l.identifier AND o.topic_index=2 '
        'WHERE c.counterparty=? AND c.address=? AND h.location=? AND h.entry_type=? '
        'AND h.type=? AND h.subtype=? AND h.ignored=0 '
        'AND NOT EXISTS (SELECT 1 FROM ignored_actions WHERE identifier=h.group_identifier) '
        'AND NOT EXISTS (SELECT 1 FROM history_events_mappings '
        'WHERE parent_identifier=h.identifier AND name=? AND value=?)',
        (
            SupportedBlockchain.ETHEREUM.value, ChainID.ETHEREUM.serialize_for_db(), POD_DEPLOYED,
            CPT_EIGENLAYER, EIGENPOD_MANAGER, LOCATION_ETHEREUM,
            HistoryBaseEntryType.EVM_EVENT.serialize_for_db(),
            HistoryEventType.INFORMATIONAL.serialize(), HistoryEventSubType.CREATE.serialize(),
            HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
        ),
    ):
        if (
            all(
                len(topic) == 32 and topic[:12] == bytes(12) and topic != bytes(32)
                for topic in (pod_topic, owner_topic)
            ) and
            bytes_to_address(owner_topic) == owner
        ):
            pods[bytes_to_address(pod_topic)] = _Pod(owner=owner, deployed=timestamp)

    return pods


def get_accounting_events(
        cursor: DBCursor,
        events_db: DBHistoryEvents,
        event_filter: HistoryEventFilterQuery,
) -> tuple[list[HistoryBaseEntry], set[int]]:
    """Include verified validator withdrawals in both accounting passes.

    A pod can be explicitly tracked. Its existing withdrawals then follow the ordinary
    account filter once, regardless of whether a deployment was decoded.
    """
    pods = _owned_pods(cursor)
    untracked = pods.keys() - {
        row[0] for row in cursor.execute(
            'SELECT account FROM blockchain_accounts WHERE blockchain=?',
            (SupportedBlockchain.ETHEREUM.value,),
        )
    } if pods else set()
    tracked = DBUntrackedWithdrawalsFilter(and_op=True)
    event_filter.filters.append(DBNestedFilter(and_op=False, filters=[
        tracked,
        DBMultiStringFilter(and_op=True, column='location_label', values=list(untracked)),
    ]) if untracked else tracked)
    events = events_db.get_history_events_internal(cursor=cursor, filter_query=event_filter)
    if len(untracked) == 0:
        return events, set()

    validators = dict(cursor.execute(
        "SELECT validator_index, withdrawal_address FROM eth2_validators "
        "WHERE ownership_proportion='1' AND withdrawal_address IS NOT NULL",
    ))
    accepted: set[int] = set()
    result: list[HistoryBaseEntry] = []
    for event in events:
        if isinstance(event, EthWithdrawalEvent) and event.location_label in untracked:
            if (
                event.identifier is None or
                event.timestamp <= pods[event.location_label].deployed or
                validators.get(event.validator_index) != event.location_label
            ):
                continue
            accepted.add(event.identifier)

        result.append(event)

    return result, accepted
