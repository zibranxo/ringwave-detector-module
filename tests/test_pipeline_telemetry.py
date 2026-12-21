from ringwave_deepfake.inference.session import CallSession, WindowVerdict


def test_shadow_verdicts_do_not_trigger_alerts_or_call_verdict():
    session = CallSession("call_shadow")

    # Stage 1 cleared, shadow lane catches a high-score fake for offline FN tracking
    session.record(WindowVerdict(0.0, 4.0, 1, "clear", 0.01))
    session.record(WindowVerdict(0.0, 4.0, 2, "verified-fake", 0.99, shadow=True))

    assert not session.alert_fired
    assert session.call_level_verdict() == "genuine"
    assert len(session.shadow_verdicts) == 1
    assert session.shadow_verdicts[0].score == 0.99
