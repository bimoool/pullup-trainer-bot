import hashlib

import pytest

from app.services.robokassa import RobokassaAPIError, RobokassaClient, _parse_operation_state

# Коды OpState/State (100=оплачен, 10=отменён, 60=отклонён/возвращён) сверены
# с официальной документацией Робокассы (docs.robokassa.ru/opstate) ПОСЛЕ
# активации магазина модерацией — не просто предположение из доки, но и
# реальный, живой запрос к API (пусть и завершившийся на проверке подписи,
# а не на завершённом платеже — OpStateExt принципиально не отдаёт статус
# тестовых платежей, только боевых). Формула подписи для OpState —
# MerchantLogin:InvId:Пароль#2 — тоже подтверждена живым запросом: подпись
# с password_1 возвращала Result/Code=1 "Неверная цифровая подпись запроса",
# ровно как задокументировано для формулы с Пароль#2.


def test_build_payment_url_contains_correct_signature_and_params():
    client = RobokassaClient(merchant_login="shop", password_1="secret", password_2="secret2")

    url = client.build_payment_url(out_sum="990.00", inv_id=42, description="Подписка")

    expected_signature = hashlib.md5(b"shop:990.00:42:secret").hexdigest()
    assert f"SignatureValue={expected_signature}" in url
    assert "MerchantLogin=shop" in url
    assert "InvId=42" in url
    assert "OutSum=990.00" in url


def test_op_state_params_signs_with_password_2_not_password_1():
    client = RobokassaClient(merchant_login="shop", password_1="secret", password_2="secret2")

    # Тест приватного хелпера — тот же приём, что для build_payment_url.
    params = client._op_state_params(42)

    expected_signature = hashlib.md5(b"shop:42:secret2").hexdigest()
    assert params["Signature"] == expected_signature
    assert params["MerchantLogin"] == "shop"
    assert params["InvoiceID"] == "42"


def _op_state_xml(*, result_code: int = 0, description: str = "OK", state_code: int | None = 100) -> str:
    state_block = f"<State><Code>{state_code}</Code></State>" if state_code is not None else ""
    return (
        '<?xml version="1.0"?>'
        '<OperationStateResponse xmlns="http://merchant.roboxchange.com/WebService/">'
        f"<Result><Code>{result_code}</Code><Description>{description}</Description></Result>"
        f"{state_block}"
        "</OperationStateResponse>"
    )


def test_parse_operation_state_returns_paid_for_code_100():
    assert _parse_operation_state(_op_state_xml(state_code=100)) == "paid"


@pytest.mark.parametrize("value", ["", "1.00", "990.01", "oops", "NaN"])
def test_new_orders_need_the_correct_payment_amount(value):
    body = _op_state_xml().replace("</State>", f"</State><Info><OutSum>{value}</OutSum></Info>")
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(body, expected_rub=990)


def test_new_orders_match_outsum_even_with_a_payer_fee():
    body = _op_state_xml().replace(
        "</State>", "</State><Info><IncSum>1000</IncSum><OutSum>990.0000</OutSum></Info>"
    )
    assert _parse_operation_state(body, expected_rub=990) == "paid"
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(_op_state_xml(), expected_rub=990)


def test_parse_operation_state_returns_failed_for_code_10():
    assert _parse_operation_state(_op_state_xml(state_code=10)) == "failed"


def test_parse_operation_state_returns_failed_for_code_60():
    # 60 — деньги пришли, но зачисление магазину отклонено и возвращено
    # покупателю (не то же самое, что 10, но с тем же практическим итогом
    # для подписки — не продлевать).
    assert _parse_operation_state(_op_state_xml(state_code=60)) == "failed"


def test_parse_operation_state_returns_pending_for_unknown_code():
    assert _parse_operation_state(_op_state_xml(state_code=5)) == "pending"


def test_parse_operation_state_disambiguates_result_code_from_state_code():
    # Result/Code = 0 (успех запроса) не должен спутаться со State/Code —
    # оба локально называются "Code", их нельзя искать без учёта вложенности.
    xml = _op_state_xml(result_code=0, state_code=100)
    assert _parse_operation_state(xml) == "paid"


def test_parse_operation_state_raises_on_nonzero_result_code():
    xml = _op_state_xml(result_code=1, description="Invalid signature", state_code=None)

    with pytest.raises(RobokassaAPIError) as exc_info:
        _parse_operation_state(xml)

    assert exc_info.value.code == 1
    assert exc_info.value.description == "Invalid signature"


@pytest.mark.parametrize("detail", [
    "<Info><OutSum>990</OutSum><OutSum>1</OutSum></Info>",
    "<Info><OutSum>990</OutSum></Info><Info><OutSum>1</OutSum></Info>",
    "<Info><OutSum>9_90</OutSum></Info>",
    "<Info><OutSum>99e1</OutSum></Info>",
    "<Info><OutSum>990<Amount>1</Amount></OutSum></Info>",
    "<State><Code>10</Code></State><Info><OutSum>990</OutSum></Info>",
    "<Result><Code>1</Code></Result><Info><OutSum>990</OutSum></Info>",
])
def test_ambiguous_or_malformed_confirmation_requires_reconciliation(detail):
    xml = _op_state_xml().replace("</State>", f"</State>{detail}")
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(xml, expected_rub=990)


def test_ambiguous_cancellation_must_not_release_order():
    xml = _op_state_xml(state_code=10).replace("</Code></State>", "</Code><Code>100</Code></State>")
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(xml, expected_rub=990)


@pytest.mark.parametrize("from_xml,to_xml", [
    ("<Code>100</Code>", "<Code>1_00</Code>"),
    ("<Code>0</Code>", "<Code>0<More>1</More></Code>"),
    ("<Code>100</Code>", "<Code>100<More>10</More></Code>"),
])
def test_state_and_result_require_one_integer_value(from_xml, to_xml):
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(_op_state_xml().replace(from_xml, to_xml))


@pytest.mark.parametrize("secondary", ["1", "990", "oops"])
def test_new_orders_require_only_one_unambiguous_outsum(secondary):
    body = _op_state_xml().replace(
        "</State>",
        f"<OutSum>{secondary}</OutSum></State><Info><OutSum>990.000000</OutSum></Info>",
    )
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(body, expected_rub=990)


def test_state_only_outsum_is_not_a_verified_merchant_amount():
    body = _op_state_xml().replace("</State>", "<OutSum>990</OutSum></State>")
    with pytest.raises(RobokassaAPIError):
        _parse_operation_state(body, expected_rub=990)
