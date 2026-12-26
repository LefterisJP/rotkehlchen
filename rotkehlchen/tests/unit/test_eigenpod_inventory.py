from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CPT_EIGENLAYER,
    EIGENPOD_MANAGER,
    POD_DEPLOYED,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails, ValidatorType
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    ChainID,
    CostBasisMethod,
    Eth2PubKey,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import address_to_bytes32, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress

pytestmark = pytest.mark.accounting_update


def _deploy(
        database: DBHandler,
        owner: ChecksumEvmAddress,
        pod: ChecksumEvmAddress,
        *,
        index: int = 17,
        case: str = 'owned',
) -> None:
    tx = replace(
        make_ethereum_transaction(
            tx_hash=make_evm_tx_hash(),
            timestamp=Timestamp(1720000200 if case == 'future' else 1720000000),
        ),
        from_address=owner, to_address=EIGENPOD_MANAGER, block_number=20000000,
    )
    event = make_evm_event(
        tx.timestamp, HistoryEventType.INFORMATIONAL, '0', HistoryEventSubType.CREATE,
        location_label=owner, address=EIGENPOD_MANAGER, counterparty=CPT_EIGENLAYER,
        tx_ref=tx.tx_hash,
    )
    event.extra_data = {'eigenpod_owner': owner, 'eigenpod_address': pod}
    evm = DBEvmTx(database)
    with database.user_write() as cursor:
        evm.add_transactions(cursor, [tx], relevant_address=owner)
        if case != 'no_receipt':
            evm.add_or_ignore_receipt_data(cursor, ChainID.ETHEREUM, {
                'transactionHash': tx.tx_hash.hex(),
                'contractAddress': None,
                'status': int(case != 'reverted'),
                'logs': [{
                    'address': make_evm_address() if case == 'wrong_manager' else EIGENPOD_MANAGER,
                    'logIndex': 0, 'data': '0x',
                    'topics': [
                        POD_DEPLOYED.hex(),
                        address_to_bytes32(
                            make_evm_address() if case == 'other_pod' else pod,
                        ).hex(),
                        address_to_bytes32(
                            make_evm_address() if case == 'other_owner' else owner,
                        ).hex(),
                    ],
                }],
            })
        DBHistoryEvents(database).add_history_event(
            cursor, event,
            mapping_values=(
                {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                if case == 'customized' else None
            ),
        )
        if case == 'ignored':
            cursor.execute(
                'INSERT INTO ignored_actions(identifier) VALUES (?)', (event.group_identifier,),
            )
        if case != 'no_validator':
            DBEth2(database).add_or_update_validators(cursor, [ValidatorDetails(
                validator_index=index,
                public_key=Eth2PubKey(f'0x{index:096x}'),
                validator_type=ValidatorType.DISTRIBUTING,
                withdrawal_address=make_evm_address() if case == 'other_credential' else pod,
                ownership_proportion=FVal('0.5') if case == 'fraction' else ONE,
            )])


def _sweep(pod: ChecksumEvmAddress, index: int = 17) -> EthWithdrawalEvent:
    return EthWithdrawalEvent(
        validator_index=index, timestamp=ts_sec_to_ms(Timestamp(1720000100)),
        amount=FVal('0.125'), withdrawal_address=pod, is_exit=False,
    )


@pytest.mark.parametrize('case', [
    'owned', 'future', 'wrong_manager', 'other_pod', 'other_owner', 'no_receipt', 'reverted',
    'no_validator', 'fraction', 'other_credential', 'customized', 'ignored', 'untracked',
    'tracked_pod',
])
def test_eigenpod_ownership(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Only add a previously excluded withdrawal when its ownership is proven."""
    _deploy(
        database, make_evm_address() if case == 'untracked' else ethereum_accounts[0],
        pod := ethereum_accounts[0] if case == 'tracked_pod' else make_evm_address(), case=case,
    )
    with database.user_write() as cursor:
        event_id = DBHistoryEvents(database).add_history_event(cursor, _sweep(pod))

    assert process_historical_balances(database, database.msg_aggregator)
    run_cost_basis(
        database, price_map={(A_ETH, Timestamp(1720000100)): 2000},
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    included = case in ('owned', 'tracked_pod')
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            "SELECT location_label, metric_value FROM event_metrics WHERE event_identifier=? "
            "AND metric_key='balance'", (event_id,),
        )) == ([(pod, '0.125')] if included else [])
        assert list(cursor.execute(
            'SELECT location_label, basis_per_unit, realized_pnl FROM event_cost_basis '
            'WHERE event_identifier=?', (event_id,),
        )) == ([(pod, '2000', '250')] if included else [])


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_direct_eigenpod_release(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        method: CostBasisMethod,
) -> None:
    """A transfer back to the owner must retain the withdrawal price across a checkpoint."""
    _deploy(database, owner := ethereum_accounts[0], pod := make_evm_address())
    add_accounting_rule(database, HistoryEventType.SPEND)
    prices = {(A_ETH, Timestamp(1720000100)): 2000, (A_ETH, Timestamp(1720000300)): 2400}
    withdrawal_id, = run_cost_basis(
        database, events=[_sweep(pod)], price_map=prices, method=method,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    assert process_historical_balances(database, database.msg_aggregator)
    with database.user_write() as cursor:
        history = DBHistoryEvents(database)
        payout_id = history.add_history_event(cursor, make_evm_event(
            Timestamp(1720000200), HistoryEventType.TRANSFER, '0.125',
            location_label=owner, address=pod, counterparty=CPT_EIGENLAYER,
        ))
        sale_id = history.add_history_event(cursor, make_evm_event(
            Timestamp(1720000300), HistoryEventType.SPEND, '0.125', location_label=owner,
        ))

    for start in (ts_sec_to_ms(Timestamp(1720000200)), None):
        if start is None:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, 0)
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        run_cost_basis(database, price_map=prices)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT basis_removed, realized_pnl FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='spend'", (sale_id,),
            ).fetchone() == ('250', '50')
            assert cursor.execute(
                "SELECT lot_created_id, realized_pnl FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='receive'", (payout_id,),
            ).fetchone() == (str(withdrawal_id), None)
            assert dict(cursor.execute(
                "SELECT location_label, metric_value FROM event_metrics WHERE event_identifier=? "
                "AND metric_key='balance'", (payout_id,),
            )) == {pod: '0', owner: '0.125'}
        assert not any(
            issue.state == 'open' for issue in DataIssuesManager(database).list_issues()
        )


@pytest.mark.parametrize('change', ['track_owner', 'partial', 'credential', 'add_validator'])
def test_eigenpod_replay_after_ownership_change(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        change: str,
) -> None:
    """A later ownership edit invalidates both materializations, even without new events."""
    owner = make_evm_address() if change == 'track_owner' else ethereum_accounts[0]
    _deploy(
        database, owner, pod := make_evm_address(),
        case='no_validator' if change == 'add_validator' else 'owned',
    )
    eth2 = DBEth2(database)
    prices = {(A_ETH, Timestamp(1720000100)): 2000}
    withdrawal_id, = run_cost_basis(
        database, [_sweep(pod)], price_map=prices,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    assert process_historical_balances(database, database.msg_aggregator)
    included = change in ('partial', 'credential')
    for replay in (False, True):
        if replay:
            with database.user_write() as cursor:
                if change == 'track_owner':
                    database.add_blockchain_accounts(cursor, [BlockchainAccountData(
                        chain=SupportedBlockchain.ETHEREUM, address=owner,
                    )])
                elif change == 'partial':
                    eth2.edit_validator_ownership(cursor, 17, FVal('0.25'))
                else:
                    eth2.add_or_update_validators(cursor, [ValidatorDetails(
                        validator_index=17,
                        public_key=Eth2PubKey(f'0x{17:096x}'),
                        validator_type=ValidatorType.DISTRIBUTING,
                        withdrawal_address=make_evm_address() if change == 'credential' else pod,
                    )])
            if change == 'track_owner':
                eth2.invalidate_withdrawals_derived_data(owner)
            with database.conn.read_ctx() as cursor:
                start = database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS)
                assert start is not None and int(start) <= 1720000100000
                assert database.get_static_cache(
                    cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                ) is not None
            assert process_historical_balances(
                database, database.msg_aggregator, from_ts=TimestampMS(int(start)),
            )
            run_cost_basis(database, price_map=prices)
            included = not included

        with database.conn.read_ctx() as cursor:
            for table in ('event_cost_basis', 'event_metrics'):
                assert cursor.execute(
                    f'SELECT COUNT(*) FROM {table} WHERE event_identifier=?',
                    (withdrawal_id,),
                ).fetchone() == (int(included),)
