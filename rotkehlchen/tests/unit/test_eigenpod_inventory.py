import json
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CPT_EIGENLAYER,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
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
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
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
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import address_to_bytes32, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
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


def _queue_event(
        owner: ChecksumEvmAddress,
        at: int,
        index: int,
        *,
        claim: bool = False,
        amount: str = '0.125',
        recipient: ChecksumEvmAddress | None = None,
) -> EvmEvent:
    event = make_evm_event(
        Timestamp(at), HistoryEventType.TRANSFER if claim else HistoryEventType.INFORMATIONAL,
        amount, location_label=owner, address=EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
        counterparty=CPT_EIGENLAYER,
    )
    event.extra_data = (
        {'delayed_withdrawals_completed': index} if claim else
        {'recipient': recipient or owner, 'delayed_withdrawal_index': index}
    )
    return event


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('batched', [False, True])
@pytest.mark.parametrize('wallet_based', [False, True])
def test_eigenpod_pending_requests(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        method: CostBasisMethod,
        batched: bool,
        wallet_based: bool,
) -> None:
    """A claim pays a prefix of one recipient's queue, independent of wallet lot ordering."""
    _deploy(database, owner := ethereum_accounts[0], pod := make_evm_address())
    add_accounting_rule(database, HistoryEventType.SPEND)
    later = EthWithdrawalEvent(
        validator_index=17, timestamp=ts_sec_to_ms(Timestamp(1720100100)), amount=FVal('0.125'),
        withdrawal_address=pod, is_exit=False,
    )
    prices = {
        (A_ETH, Timestamp(1720000100)): 2000, (A_ETH, Timestamp(1720100100)): 2600,
        (A_ETH, Timestamp(1720200200)): 3000,
    }
    first, _, second, request = run_cost_basis(
        database,
        [
            _sweep(pod), _queue_event(owner, 1720000200, 0),
            later, _queue_event(owner, 1720100200, 1),
        ],
        price_map=prices, method=method, wallet_based_cost_tracking=wallet_based,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    assert process_historical_balances(database, database.msg_aggregator)
    with database.user_write() as cursor:
        assert cursor.execute(
            "SELECT location_label, metric_value FROM event_metrics WHERE event_identifier=? "
            "AND protocol=? AND metric_key='balance'", (request, CPT_EIGENLAYER),
        ).fetchone() == (pod, '0.25')
        history = DBHistoryEvents(database)
        claim = history.add_history_event(cursor, _queue_event(
            owner, 1720200100, 2 if batched else 1, claim=True,
            amount='0.25' if batched else '0.125',
        ))
        sale = history.add_history_event(cursor, make_evm_event(
            Timestamp(1720200200), HistoryEventType.SPEND, '0.25' if batched else '0.125',
            location_label=owner,
        ))
        if batched is False:
            final = history.add_history_event(
                cursor, _queue_event(owner, 1720300100, 2, claim=True),
            )

    for start in (ts_sec_to_ms(Timestamp(1720200100)), None):
        if start is None:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, 0)
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        restored: list[TimestampMS] = []
        with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
            historian.return_value.query_historical_price.side_effect = (
                lambda from_asset, to_asset, timestamp: Price(FVal(prices[from_asset, timestamp]))
            )
            assert process_cost_basis(
                database, database.msg_aggregator, on_checkpoint_restored=restored.append,
            )
        assert restored == ([1720100200001] if start is not None else [])
        with database.conn.read_ctx() as cursor:
            consumed = json.loads(cursor.execute(
                "SELECT lots_consumed_json FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='spend'", (sale,),
            ).fetchone()[0])
            assert {lot['acquired_at'] for lot in consumed} == (
                {1720000100, 1720100100} if batched else {1720000100}
            )
            assert cursor.execute(
                "SELECT metric_value FROM event_metrics WHERE event_identifier=? "
                "AND protocol=? AND metric_key='balance'", (claim, CPT_EIGENLAYER),
            ).fetchone() == ('0' if batched else '0.125',)
            assert cursor.execute(
                "SELECT basis_removed, post_spend_basis_remaining, realized_pnl FROM "
                "event_cost_basis WHERE event_identifier=? AND direction='spend'", (claim,),
            ).fetchone() == (('575', '0', '0') if batched else ('250', '325', '0'))
            assert cursor.execute(
                "SELECT basis_removed, realized_pnl FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='spend'", (sale,),
            ).fetchone() == (('575', '175') if batched else ('250', '125'))
            if batched is False:
                assert cursor.execute(
                    "SELECT lot_created_id, basis_per_unit FROM event_cost_basis "
                    "WHERE event_identifier=? AND direction='receive'", (final,),
                ).fetchone() == (str(second), '2600')
            assert set(cursor.execute(
                "SELECT lot_created_id FROM event_cost_basis WHERE event_identifier=? "
                "AND direction='receive'", (claim,),
            ).fetchone()[0].split(',')) == ({str(first), str(second)} if batched else {str(first)})
        assert not any(
            issue.state == 'open' for issue in DataIssuesManager(database).list_issues()
        )


@pytest.mark.parametrize('case', [
    'missing', 'wrong_count', 'wrong_amount', 'forwarded', 'edited', 'gap', 'duplicate',
    'legacy', 'malformed', 'ignored', 'customized_claim',
])
def test_unproven_eigenpod_claim(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Never use a similar amount or another beneficiary's request as proof of a release."""
    _deploy(database, owner := ethereum_accounts[0], pod := make_evm_address())
    request = _queue_event(
        owner, 1720000200, int(case == 'gap'),
        recipient=make_evm_address() if case == 'forwarded' else owner,
    )
    if case == 'legacy':
        request.extra_data = None
    elif case == 'malformed':
        request.extra_data = {'recipient': owner, 'delayed_withdrawal_index': False}

    history = DBHistoryEvents(database)
    custom = {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
    with database.user_write() as cursor:
        history.add_history_event(cursor, _sweep(pod))
        if case != 'missing':
            history.add_history_event(
                cursor, request, mapping_values=custom if case == 'edited' else None,
            )
        if case == 'ignored':
            cursor.execute(
                'INSERT INTO ignored_actions(identifier) VALUES (?)', (request.group_identifier,),
            )
        if case == 'duplicate':
            history.add_history_event(cursor, _queue_event(owner, 1720000201, 0))

        claim = history.add_history_event(
            cursor, _queue_event(
                owner, 1720100000, 2 if case == 'wrong_count' else 1, claim=True,
                amount='0.1' if case == 'wrong_amount' else '0.125',
            ),
            mapping_values=custom if case == 'customized_claim' else None,
        )
    assert process_historical_balances(database, database.msg_aggregator)
    run_cost_basis(
        database, price_map={(A_ETH, Timestamp(1720000100)): 2000},
        wallet_based_cost_tracking=True, eth_staking_taxable_after_withdrawal_enabled=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM event_metrics WHERE event_identifier=? AND protocol=?',
            (claim, CPT_EIGENLAYER),
        ).fetchone() is None
        assert cursor.execute(
            "SELECT location_label, basis_removed FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='spend'", (claim,),
        ).fetchone() == (EIGENPOD_DELAYED_WITHDRAWAL_ROUTER, '0')
    assert any(
        issue.event_identifier == claim and issue.kind == IssueKind.MISSING_COST_BASIS
        for issue in DataIssuesManager(database).list_issues()
    )


@pytest.mark.parametrize('number_of_eth_accounts', [2])
def test_same_router_distinct_owners(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Both queues start at index zero. Claim the second one first at the same amount."""
    owner, other = ethereum_accounts
    _deploy(database, owner, pod := make_evm_address())
    _deploy(database, other, second_pod := make_evm_address(), index=18)
    first, _, second, _, other_claim, claim = run_cost_basis(
        database,
        [
            _sweep(pod),
            _queue_event(owner, 1720000200, 0),
            EthWithdrawalEvent(
                validator_index=18, timestamp=ts_sec_to_ms(Timestamp(1720000300)),
                amount=FVal('0.125'), withdrawal_address=second_pod, is_exit=False,
            ),
            _queue_event(other, 1720000400, 0),
            _queue_event(other, 1720100100, 1, claim=True),
            _queue_event(owner, 1720100200, 1, claim=True),
        ],
        price_map={(A_ETH, Timestamp(1720000100)): 2000, (A_ETH, Timestamp(1720000300)): 2600},
        eth_staking_taxable_after_withdrawal_enabled=True, wallet_based_cost_tracking=True,
    )
    assert process_historical_balances(database, database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            "SELECT location_label, lot_created_id, basis_per_unit FROM event_cost_basis "
            "WHERE event_identifier IN (?, ?) AND direction='receive' ORDER BY timestamp",
            (claim, other_claim),
        )) == [(other, str(second), '2600'), (owner, str(first), '2000')]
        assert list(cursor.execute(
            'SELECT location_label, metric_value FROM event_metrics WHERE protocol=? '
            'AND event_identifier IN (?, ?) ORDER BY timestamp',
            (CPT_EIGENLAYER, claim, other_claim),
        )) == [(second_pod, '0'), (pod, '0')]


@pytest.mark.parametrize('missing_price', [False, True])
def test_eigenpod_exit_and_reward(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        missing_price: bool,
) -> None:
    """Carry principal and reward separately. A payout price cannot replace a missing quote."""
    _deploy(database, owner := ethereum_accounts[0], pod := make_evm_address())
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, _, withdrawal, _, claim, sale = run_cost_basis(
        database,
        [
            make_evm_event(
                Timestamp(1710000000), HistoryEventType.RECEIVE, '32', location_label=owner,
            ),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(), validator_index=17, sequence_index=0,
                timestamp=ts_sec_to_ms(Timestamp(1710000100)), amount=FVal(32), depositor=owner,
            ),
            EthWithdrawalEvent(
                validator_index=17, timestamp=ts_sec_to_ms(Timestamp(1720000100)),
                amount=FVal('32.125'), withdrawal_address=pod, is_exit=True,
            ),
            _queue_event(owner, 1720000200, 0, amount='32.125'),
            _queue_event(owner, 1720100100, 1, claim=True, amount='32.125'),
            make_evm_event(
                Timestamp(1720100200), HistoryEventType.SPEND, '32.125', location_label=owner,
            ),
        ],
        price_map={
            (A_ETH, Timestamp(1710000000)): 1000, (A_ETH, Timestamp(1710000100)): 1050,
            (A_ETH, Timestamp(1720000100)): None if missing_price else 2000,
            (A_ETH, Timestamp(1720100100)): 2550, (A_ETH, Timestamp(1720100200)): 3000,
        },
        eth_staking_taxable_after_withdrawal_enabled=True, wallet_based_cost_tracking=True,
    )
    assert process_historical_balances(database, database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed, realized_pnl FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='spend'", (sale,),
        ).fetchone() == (('32000', '64375') if missing_price else ('32250', '64125'))
        assert cursor.execute(
            "SELECT lot_created_id, realized_pnl FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='receive'", (claim,),
        ).fetchone() == (f'{buy},{withdrawal}', None)
    assert [
        issue.event_identifier for issue in DataIssuesManager(database).list_issues()
        if issue.kind == IssueKind.MISSING_PRICE
    ] == ([withdrawal] if missing_price else [])
