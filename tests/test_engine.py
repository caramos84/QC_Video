import copy
from pathlib import Path

from rules.engine import run_qc, run_qc_from_paths
from rules.models import FindingStatus, Severity, Verdict

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_run_qc_all_pass_still_review_due_to_coverage(asset_pass, test_profile, catalog, scoring_config):
    # Las 26 reglas del catálogo son implementable: true, pero asset_pass
    # deliberadamente no trae datos para 6 de ellas (las 3 SEMANTICA_* del paso 4
    # y las 3 de este paso) -- cobertura 20/26 = 76.9% < 80% -> REVIEW, aunque
    # el score sea 100. Es la decisión de negocio confirmada con el usuario
    # (scoring_config.yaml: pass_min_coverage_pct). Ver
    # test_run_qc_full_coverage_all_pass_is_pass para el caso simétrico en 100%.
    report = run_qc(asset_pass, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)
    implementable_findings = [f for f in report.findings if f.status != FindingStatus.NOT_EVALUATED]
    assert all(f.status == FindingStatus.PASS for f in implementable_findings)
    assert report.score_summary.score == 100
    assert report.score_summary.verdict == Verdict.REVIEW


def test_run_qc_critical_aspect_ratio_mismatch_fails(asset_fail_critical, test_profile, catalog, scoring_config):
    report = run_qc(asset_fail_critical, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)
    aspect_finding = next(f for f in report.findings if f.rule_id == "TECH_ASPECT_RATIO")
    assert aspect_finding.status == FindingStatus.FAIL
    assert aspect_finding.severity == Severity.CRITICO
    assert report.score_summary.verdict == Verdict.FAIL


def test_run_qc_missing_visual_audio_sections_degrades_gracefully(
    asset_missing_data, test_profile, catalog, scoring_config
):
    # No debe lanzar excepción aunque visual/audio sean null.
    report = run_qc(asset_missing_data, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)

    by_id = {f.rule_id: f for f in report.findings}
    # Metadata técnica sí existe -> se evalúa.
    assert by_id["TECH_ASPECT_RATIO"].status == FindingStatus.PASS
    # audio_present viene de asset.metadata, no de audio.summary -> se evalúa (y falla, es False).
    assert by_id["SONORA_AUDIO_PRESENT"].status == FindingStatus.FAIL
    # Todo lo que depende de visual.summary / audio.summary -> NOT_EVALUATED, no crash.
    assert by_id["VISUAL_TEXT_PRESENCE"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SONORA_SPEECH_DETECTED"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SONORA_SILENCE_DETECTION"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SONORA_VOLUME_LOUDNESS"].status == FindingStatus.NOT_EVALUATED


def test_brief_severity_override_applies_even_when_not_evaluated(asset_pass, test_profile, test_brief, catalog, scoring_config):
    # asset_pass no trae visual.summary.product_detection -- VISUAL_PRODUCT_DETECTION
    # (implementable: true desde este paso) cae a NOT_EVALUATED via el gating
    # estándar de requires_fields, exactamente el mismo mecanismo que SEMANTICA_*.
    # test_brief SÍ trae semantic.product_description, pero eso solo le importa a
    # Notebook 02 (rules/ nunca lo lee) -- por eso sigue NOT_EVALUATED igual.
    report = run_qc(asset_pass, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    product_finding = next(f for f in report.findings if f.rule_id == "VISUAL_PRODUCT_DETECTION")
    assert product_finding.status == FindingStatus.NOT_EVALUATED
    assert "visual.summary.product_detection" in product_finding.reason
    assert product_finding.severity == Severity.CRITICO  # el override del brief sigue aplicando
    assert report.brief_id == "test_brief"


def test_visual_composition_and_music_voice_not_evaluated_when_absent(asset_pass, test_profile, catalog, scoring_config):
    # asset_pass no trae composition_analysis/music_voice_analysis -- ambas
    # reglas (implementable: true, sin gating de brief) caen a NOT_EVALUATED
    # via el mismo gating estándar de requires_fields, nunca por falta de
    # configuración del brief (no hay nada que configurar para ellas).
    report = run_qc(asset_pass, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)
    by_id = {f.rule_id: f for f in report.findings}
    assert by_id["VISUAL_COMPOSITION"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SONORA_MUSIC_VS_VOICE"].status == FindingStatus.NOT_EVALUATED


def test_logo_presence_and_safe_zone_evaluated_and_pass_with_brief(asset_pass, test_profile, test_brief, catalog, scoring_config):
    report = run_qc(asset_pass, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    presence = next(f for f in report.findings if f.rule_id == "VISUAL_LOGO_PRESENCE")
    safe_zone = next(f for f in report.findings if f.rule_id == "VISUAL_LOGO_SAFE_ZONE")
    assert presence.status == FindingStatus.PASS
    assert presence.severity == Severity.CRITICO  # el override del brief sigue aplicando una vez evaluado
    assert safe_zone.status == FindingStatus.PASS


def test_cta_detection_evaluated_and_passes_with_brief(asset_pass, test_profile, test_brief, catalog, scoring_config):
    report = run_qc(asset_pass, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    cta_finding = next(f for f in report.findings if f.rule_id == "VISUAL_CTA_DETECTION")
    assert cta_finding.status == FindingStatus.PASS
    assert cta_finding.severity == Severity.ERROR_DE_MARCA  # el override del brief sigue aplicando una vez evaluado


def test_dominant_color_evaluated_and_passes_with_brief(asset_pass, test_profile, test_brief, catalog, scoring_config):
    report = run_qc(asset_pass, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    color_finding = next(f for f in report.findings if f.rule_id == "VISUAL_DOMINANT_COLOR")
    assert color_finding.status == FindingStatus.PASS


def test_silence_and_loudness_evaluated_and_pass(asset_pass, test_profile, catalog, scoring_config):
    report = run_qc(asset_pass, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)
    silence = next(f for f in report.findings if f.rule_id == "SONORA_SILENCE_DETECTION")
    loudness = next(f for f in report.findings if f.rule_id == "SONORA_VOLUME_LOUDNESS")
    assert silence.status == FindingStatus.PASS
    assert loudness.status == FindingStatus.PASS


def test_semantic_rules_not_evaluated_when_absent(asset_pass, test_profile, test_brief, catalog, scoring_config):
    # asset_pass no trae "semantic" -- las 3 reglas SEMANTICA_* deben caer a
    # NOT_EVALUATED via el gating existente de requires_fields, sin código nuevo.
    report = run_qc(asset_pass, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    by_id = {f.rule_id: f for f in report.findings}
    assert by_id["SEMANTICA_MESSAGE_COMPLIANCE"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SEMANTICA_BRAND_POSITIONING"].status == FindingStatus.NOT_EVALUATED
    assert by_id["SEMANTICA_GUIDELINE_COMPLIANCE"].status == FindingStatus.NOT_EVALUATED


def test_semantic_rules_pass_flips_verdict_to_pass(asset_pass, test_profile, test_brief, catalog, scoring_config):
    # Con las 3 reglas semánticas evaluadas y compliant, la cobertura sube de
    # 20/26 (76.9%) a 23/26 (88.5%) -- por encima del umbral de 80% -- y el
    # veredicto pasa de REVIEW a PASS (decisión de negocio en scoring_config.yaml).
    ak = copy.deepcopy(asset_pass)
    ak["semantic"] = {
        "message_compliance": {
            "compliant": True,
            "reasoning": "El OCR y la transcripción comunican los mensajes clave.",
            "matched_messages": ["Envio gratis en compras desde $50.000"],
            "missing_messages": [],
        },
        "brand_positioning": {
            "compliant": True,
            "reasoning": "El tono es cercano y consistente con el posicionamiento del brief.",
        },
        "guideline_compliance": {
            "compliant": True,
            "reasoning": "Cumple lineamientos generales de tono y disclaimer.",
            "disclaimer_check": {"required": True, "found": True, "matched_text": "Aplican términos y condiciones"},
        },
    }
    report = run_qc(ak, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    by_id = {f.rule_id: f for f in report.findings}
    assert by_id["SEMANTICA_MESSAGE_COMPLIANCE"].status == FindingStatus.PASS
    assert by_id["SEMANTICA_BRAND_POSITIONING"].status == FindingStatus.PASS
    assert by_id["SEMANTICA_GUIDELINE_COMPLIANCE"].status == FindingStatus.PASS
    assert report.score_summary.coverage_pct > 80
    assert report.score_summary.verdict == Verdict.PASS


def test_visual_and_sonora_gemini_rules_pass_flips_verdict_toward_pass(asset_pass, test_profile, catalog, scoring_config):
    ak = copy.deepcopy(asset_pass)
    ak["visual"]["summary"]["product_detection"] = {
        "identifiable": True,
        "reasoning": "el kit escolar es claramente visible en los frames",
    }
    ak["visual"]["summary"]["composition_analysis"] = {
        "well_composed": True,
        "reasoning": "buen encuadre, jerarquía visual clara",
        "issues": [],
    }
    ak["audio"]["summary"]["music_voice_analysis"] = {
        "narration_audible": True,
        "reasoning": "la narración se escucha claramente sobre la música de fondo",
        "whisper_avg_no_speech_prob": 0.03,
    }
    report = run_qc(ak, test_profile, brief=None, catalog=catalog, scoring_config=scoring_config)
    by_id = {f.rule_id: f for f in report.findings}
    assert by_id["VISUAL_PRODUCT_DETECTION"].status == FindingStatus.PASS
    assert by_id["VISUAL_COMPOSITION"].status == FindingStatus.PASS
    assert by_id["SONORA_MUSIC_VS_VOICE"].status == FindingStatus.PASS
    assert report.score_summary.coverage_pct > 80
    assert report.score_summary.verdict == Verdict.PASS


def test_run_qc_full_coverage_all_pass_is_pass(asset_pass, test_profile, test_brief, catalog, scoring_config):
    # Última pieza del catálogo (26/26 implementable): con TODOS los datos
    # presentes y compliant -- las 3 SEMANTICA_* del paso 4 más las 3 de este
    # paso -- se alcanza 100% de cobertura y el veredicto es PASS de verdad,
    # no solo REVIEW. Valida la regla de negocio de cobertura desde el otro lado.
    ak = copy.deepcopy(asset_pass)
    ak["semantic"] = {
        "message_compliance": {
            "compliant": True,
            "reasoning": "ok",
            "matched_messages": ["Envio gratis en compras desde $50.000"],
            "missing_messages": [],
        },
        "brand_positioning": {"compliant": True, "reasoning": "ok"},
        "guideline_compliance": {
            "compliant": True,
            "reasoning": "ok",
            "disclaimer_check": {"required": True, "found": True, "matched_text": "Aplican términos y condiciones"},
        },
    }
    ak["visual"]["summary"]["product_detection"] = {"identifiable": True, "reasoning": "ok"}
    ak["visual"]["summary"]["composition_analysis"] = {"well_composed": True, "reasoning": "ok", "issues": []}
    ak["audio"]["summary"]["music_voice_analysis"] = {
        "narration_audible": True,
        "reasoning": "ok",
        "whisper_avg_no_speech_prob": 0.02,
    }
    report = run_qc(ak, test_profile, brief=test_brief, catalog=catalog, scoring_config=scoring_config)
    assert report.score_summary.coverage_pct == 100.0
    assert report.score_summary.score == 100
    assert report.score_summary.verdict == Verdict.PASS


def test_run_qc_from_paths_matches_run_qc(asset_missing_data, test_profile):
    report_from_paths = run_qc_from_paths(
        FIXTURES_DIR / "asset_knowledge_missing_data.json",
        FIXTURES_DIR / "profile_test.yaml",
    )
    assert report_from_paths.profile_id == "test_profile"
    assert report_from_paths.asset_id == "fixture_missing_data.mp4"
    assert len(report_from_paths.findings) == 26
