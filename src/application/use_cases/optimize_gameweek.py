import logging
from typing import Callable, List, Optional, Dict, Any

from ...domain.interfaces.data_repository import IDataRepository
from ...domain.interfaces.fpl_gateway import IFPLGateway
from ...domain.interfaces.xp_engine import IXPEngine
from ...domain.interfaces.optimizer import IOptimizer
from ...domain.interfaces.ai_advisor import IAIAdvisor
from ...domain.interfaces.notifier import INotifier
from ...domain.models.player import Player
from ..dtos.gameweek_dto import GameweekPlanDTO

logger = logging.getLogger("OptimizeGameweekUseCase")


class OptimizeGameweekUseCase:
    """Orchestrates end-to-end squad analysis, optimization, AI consulting, and execution."""

    def __init__(
        self,
        repository: IDataRepository,
        fpl_gateway: IFPLGateway,
        xp_engine: IXPEngine,
        optimizer_factory: Callable[[List[Player]], IOptimizer],
        ai_advisor: IAIAdvisor,
        notifier: INotifier,
        news_service: Optional[Any] = None,
        press_analyst: Optional[Any] = None,
        gold_rule_config: Optional[Any] = None
    ):
        self.repository = repository
        self.gateway = fpl_gateway
        self.xp_engine = xp_engine
        self.optimizer_factory = optimizer_factory
        self.advisor = ai_advisor
        self.notifier = notifier

        if gold_rule_config is None:
            try:
                from ...infrastructure.analysis.gold_rule_loader import load_gold_rule_config
                self.gold_rule_config = load_gold_rule_config()
            except Exception:
                self.gold_rule_config = None
        else:
            self.gold_rule_config = gold_rule_config

        if news_service is None:
            from ...infrastructure.news.premier_league_news import PremierLeagueNewsService
            self.news_service = PremierLeagueNewsService()
        else:
            self.news_service = news_service

        if press_analyst is None:
            from ...infrastructure.ai.press_conference_analyst import PressConferenceAnalyst
            self.press_analyst = PressConferenceAnalyst()
        else:
            self.press_analyst = press_analyst

    def execute(
        self,
        team_id: int,
        dry_run: bool = True,
        max_hits: int = 1,
        horizon_weeks: int = 3,
        horizon_decay: float = 0.85
    ) -> GameweekPlanDTO:
        # 1. Login if possible
        self.gateway.login()

        # 2. Get Gameweek schedule & auto-calibrate any finished logged GWs (100% Pure AI)
        current_gw, next_gw, deadline = self.repository.get_current_and_next_gw()
        if next_gw is None:
            next_gw = (current_gw or 1) + 1

        try:
            bs_events = self.repository.get_bootstrap().get("events", [])
            finished_gws = [e["id"] for e in bs_events if e.get("finished")]
            if finished_gws:
                from ...infrastructure.analysis.prediction_logger import PredictionLogger
                PredictionLogger().auto_calibrate_finished_gws(finished_gws=finished_gws, notifier=self.notifier)
        except Exception as e:
            logger.debug(f"Auto-calibration check skipped: {e}")

        # 3. Get team status and picks
        team_status = self.gateway.get_my_team(team_id)
        raw_picks = team_status.get("picks", [])
        if not raw_picks:
            raise ValueError(f"No squad picks retrieved for team ID {team_id}.")

        bank = team_status.get("bank", 0.0)
        free_transfers = team_status.get("free_transfers", 1)
        transfers_made = team_status.get("transfers_made", 0)
        rank = team_status.get("rank")
        total_points = team_status.get("total_points", 0)
        team_value = team_status.get("team_value", 100.0)
        chips_available = team_status.get("chips_available", {})
        manager_name = team_status.get("manager_name", "FPL Manager")
        team_name = team_status.get("team_name", "FPL Squad")

        # 4. Compute xP across all players & perform NLP Press Conference Analysis
        all_players = self.repository.get_all_players()
        squad_ids = {pick.get("element") for pick in raw_picks}

        # Track squad members + elite form targets
        tracked_candidates = [
            p for p in all_players 
            if p.id in squad_ids or p.form >= 4.0 or p.selected_by_percent >= 15.0
        ]
        tracked_dicts = [
            {
                "id": p.id,
                "web_name": p.name,
                "team_name": p.team_name,
                "status": p.status,
                "chance_of_playing_next_round": p.chance_of_playing_next_round
            }
            for p in tracked_candidates
        ]

        nlp_insights: Dict[int, Dict[str, Any]] = {}
        try:
            raw_news = self.news_service.fetch_recent_news()
            relevant_news = self.news_service.filter_tactical_and_injury_news(
                raw_news, [p.name for p in tracked_candidates]
            )
            fpl_flags = [
                {
                    "player_id": p.id,
                    "web_name": p.name,
                    "status": p.status,
                    "chance_of_playing": p.chance_of_playing_next_round,
                    "news": p.news
                }
                for p in tracked_candidates if p.news or p.status != "a"
            ]
            if relevant_news or fpl_flags:
                nlp_insights = self.press_analyst.analyze_news(relevant_news, fpl_flags, tracked_dicts)
        except Exception as e:
            logger.warning(f"Error during NLP press conference analysis: {e}")

        team_fixtures = self.repository.get_team_fixtures(next_gw, weeks_ahead=horizon_weeks)
        enriched_players = self.xp_engine.enrich_players_with_horizon_xp(
            players=all_players,
            team_fixtures=team_fixtures,
            next_gw=next_gw,
            weeks_ahead=horizon_weeks,
            decay=horizon_decay,
            nlp_insights=nlp_insights
        )
        players_by_id = {p.id: p for p in enriched_players}


        # Map current squad picks
        current_squad: List[Player] = []
        for pick in raw_picks:
            p_id = pick.get("element")
            if p_id in players_by_id:
                p = players_by_id[p_id]
                p.selling_price = pick.get("selling_price", p.now_cost)
                p.purchase_price = pick.get("purchase_price", p.now_cost)
                current_squad.append(p)

        # 5. Solve optimization (formation, captain, transfers, chips)
        if self.gold_rule_config and self.gold_rule_config.is_active:
            logger.info(
                f"Applying {len(self.gold_rule_config.extracted_rules)} Hindsight Gold Rules "
                f"to GW{next_gw} optimization (Aggressive Hits: {self.gold_rule_config.aggressive_hits_enabled}, "
                f"Midfield Bonus: +{self.gold_rule_config.midfield_formation_bonus}, "
                f"Captain Mid Multiplier: {self.gold_rule_config.captain_mid_multiplier}x)."
            )

        try:
            optimizer = self.optimizer_factory(enriched_players, gold_rule_config=self.gold_rule_config)
        except TypeError:
            optimizer = self.optimizer_factory(enriched_players)

        # Per-GW Transfer Lock: never stack hits if transfers were already executed this GW
        effective_max_hits = max_hits
        if transfers_made > 0 and free_transfers == 0:
            logger.info(
                f"Per-GW Transfer Lock active: {transfers_made} transfer(s) already made in GW{next_gw} "
                f"and 0 free transfers left. Forcing max_hits=0 to prevent duplicate hit stacking."
            )
            effective_max_hits = 0

        plan = optimizer.optimize_transfers(
            current_squad=current_squad,
            bank=bank,
            free_transfers=free_transfers,
            max_hits=effective_max_hits,
            chips_available=chips_available,
            next_gw=next_gw
        )

        # 5a. Pure AI Autonomous Wildcard / Free Hit Execution when recommended (HIGH) & no bboost/3xc active
        transfer_chip: Optional[str] = None
        chip_rec = plan.chip_recommendation or {}
        rec_chip_name = chip_rec.get("recommended_chip")
        if (
            rec_chip_name in ("wildcard", "freehit")
            and not chip_rec.get("auto_activate_chip")
            and chips_available.get(rec_chip_name, 0) > 0
            and transfers_made == 0
        ):
            try:
                from ...infrastructure.optimization.initial_squad_builder import InitialSquadBuilder
                from ...infrastructure.optimization.lineup_solver import LineupSolver
                from ...domain.models.transfer import Transfer

                wc_budget = round(
                    sum((p.selling_price or p.now_cost) for p in current_squad) / 10.0 + bank,
                    1,
                )
                # Free Hit optimizes purely for 1 GW; Wildcard optimizes for 5-GW horizon
                chip_horizon = 1 if rec_chip_name == "freehit" else 5
                wc_fixtures = self.repository.get_team_fixtures(next_gw, weeks_ahead=chip_horizon)
                wc_candidates = self.xp_engine.enrich_players_with_horizon_xp(
                    players=[p.clone() for p in all_players],
                    team_fixtures=wc_fixtures,
                    next_gw=next_gw,
                    weeks_ahead=chip_horizon,
                    decay=horizon_decay,
                    nlp_insights=nlp_insights,
                )
                wc_res = InitialSquadBuilder().solve(
                    all_players=wc_candidates,
                    budget=wc_budget,
                    min_starter_chance=75,
                )
                wc_squad = wc_res.get("squad_15", [])
                if len(wc_squad) == 15:
                    curr_by_id = {p.id: p for p in current_squad}
                    wc_by_id = {p.id: p for p in wc_squad}
                    out_list = [p for p in current_squad if p.id not in wc_by_id]
                    in_list = [p for p in wc_squad if p.id not in curr_by_id]

                    # Pair outgoing & incoming strictly by position for FPL /api/transfers/
                    wc_transfers: List[Transfer] = []
                    for pos in ("GK", "DEF", "MID", "FWD"):
                        outs_p = [p for p in out_list if p.position == pos]
                        ins_p = [p for p in in_list if p.position == pos]
                        for po, pi in zip(outs_p, ins_p):
                            wc_transfers.append(Transfer(player_out=po, player_in=pi))

                    if wc_transfers and len(wc_transfers) == len(out_list):
                        wc_lineup = LineupSolver(gold_rule_config=self.gold_rule_config).solve(wc_squad)
                        plan.transfers = wc_transfers
                        plan.hits = 0
                        plan.hits_cost = 0
                        plan.new_players = wc_squad
                        plan.final_lineup = wc_lineup
                        plan.new_bank = round(wc_budget - sum(p.cost for p in wc_squad), 1)
                        transfer_chip = rec_chip_name
                        logger.info(
                            f"Pure AI {rec_chip_name.upper()} activated for GW{next_gw}: {len(wc_transfers)} transfers, "
                            f"budget £{wc_budget:.1f}m, new bank £{plan.new_bank:.1f}m."
                        )
            except Exception as e:
                logger.warning(f"Autonomous {rec_chip_name} builder skipped: {e}")

        # 5b. Log pre-deadline Out-of-Sample prediction snapshot for post-GW calibration
        try:
            from ...infrastructure.analysis.prediction_logger import PredictionLogger
            PredictionLogger().log_pre_deadline(
                gw=next_gw,
                all_players=enriched_players,
                plan=plan,
                deadline=deadline,
            )
        except Exception as e:
            logger.debug(f"Could not save pre-deadline prediction log: {e}")

        # 6. Consult Gemini AI Advisor for tactical briefing
        gold_rules_list = (
            self.gold_rule_config.extracted_rules
            if (self.gold_rule_config and self.gold_rule_config.is_active)
            else None
        )
        briefing = self.advisor.generate_briefing(
            gw=next_gw,
            deadline=deadline,
            current_squad=current_squad,
            recommended_transfers=plan.transfers,
            lineup=plan.final_lineup,
            points_gain=plan.net_gain,
            hits_cost=plan.hits_cost,
            bank=plan.new_bank,
            rank=rank,
            chips_available=chips_available,
            chip_recommendation=plan.chip_recommendation,
            market_trends=enriched_players,
            leagues=team_status.get("leagues", []),
            gold_rules=gold_rules_list
        )

        # 7. Execute changes on FPL account if live
        execution_status: Dict[str, Any] = {"dry_run": dry_run}
        if not dry_run:
            # Deadline Window Guard: block live transfers if deadline is > 24 hours away (e.g. international break)
            skip_live_transfers = False
            if deadline:
                try:
                    from datetime import datetime, timezone
                    dl_dt = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                    hours_until_dl = (dl_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
                    if hours_until_dl > 24.0:
                        skip_live_transfers = True
                        logger.warning(
                            f"Deadline Window Guard: GW{next_gw} deadline is {hours_until_dl:.1f}h away (>24h). "
                            f"Skipping live transfers to prevent premature international-break hits."
                        )
                        execution_status["transfers"] = {
                            "status": "skipped_early_window",
                            "success": True,
                            "hours_until_deadline": round(hours_until_dl, 1)
                        }
                except Exception as e:
                    logger.debug(f"Could not parse deadline '{deadline}' for window guard: {e}")

            execution_status["success"] = True
            if plan.transfers and not skip_live_transfers:
                trans_res = self.gateway.make_transfers(
                    team_id=team_id,
                    transfers=plan.transfers,
                    next_gw=next_gw,
                    chip=transfer_chip
                )
                execution_status["transfers"] = trans_res
                if transfer_chip == "wildcard" and (trans_res.get("status") == "success" or trans_res.get("success")):
                    self.notifier.send_message(
                        f"🃏 <b>[Pure AI] تم تفعيل خاصية Wildcard تلقائياً للجولة {next_gw}!</b> ✅\n"
                        f"• عدد التبديلات: {len(plan.transfers)} لاعب (تكلفة 0 سوالب)\n"
                        f"• الرصيد المتبقي بعد إعادة البناء: £{plan.new_bank:.1f}m"
                    )
                if trans_res.get("status") != "success" and not trans_res.get("success"):
                    # Transfers failed -> planned lineup contains players we don't own; re-solve on current squad
                    try:
                        from ...infrastructure.optimization.lineup_solver import LineupSolver
                        enriched_by_id = {p.id: p for p in enriched_players}
                        owned = [enriched_by_id.get(p.id, p) for p in current_squad]
                        if len(owned) == 15:
                            plan.final_lineup = LineupSolver(gold_rule_config=self.gold_rule_config).solve(owned)
                            plan.transfers = []
                            logger.warning("Transfers failed: lineup re-optimized on the current (unchanged) squad.")
                    except Exception as e:
                        logger.error(f"Fallback lineup re-solve failed: {e}")
                    execution_status["success"] = False
                    execution_status["error"] = trans_res.get("error", "فشل تنفيذ التبديل على موقع FPL")
                    self.notifier.send_message(
                        f"🚨 <b>تنبيه عاجل: فشل تنفيذ التبديلات على موقع FPL!</b> ❌\n\n"
                        f"• التفاصيل: {trans_res.get('error', 'رفض سيرفر FPL الطلب')}\n"
                        f"⚠️ يرجى الدخول لموقع الفانتازي وعمل التبديلات يدوياً فوراً!"
                    )

            # Determine safe auto-activated chip (bboost / 3xc only, and never alongside wildcard)
            active_chip = None
            if not skip_live_transfers and not transfer_chip and plan.chip_recommendation:
                cand_chip = plan.chip_recommendation.get("auto_activate_chip")
                if cand_chip in ("bboost", "3xc"):
                    active_chip = cand_chip
                    logger.info(f"Auto-activating chip '{active_chip}' for GW{next_gw}.")

            lineup_res = self.gateway.set_lineup(
                team_id=team_id,
                picks_payload=plan.final_lineup.api_picks,
                chip=active_chip
            )
            execution_status["lineup"] = lineup_res
            if lineup_res.get("status") != "success" and not lineup_res.get("success"):
                execution_status["success"] = False
                execution_status["error"] = lineup_res.get("error", "فشل اعتماد التشكيلة والكابتن على موقع FPL")
                self.notifier.send_message(
                    f"🚨 <b>تنبيه عاجل: فشل اعتماد التشكيلة والكابتن على موقع FPL!</b> ❌\n\n"
                    f"• التفاصيل: {lineup_res.get('error', 'رفض سيرفر FPL الطلب')}\n"
                    f"⚠️ يرجى الدخول لموقع الفانتازي واختيار الكابتن والتشكيل يدوياً!"
                )
            elif execution_status["success"]:
                # Verify live squad on FPL servers
                verified, v_details = self.gateway.verify_live_squad(
                    team_id=team_id,
                    expected_captain_id=plan.final_lineup.captain.id,
                    expected_starter_ids=[p.id for p in plan.final_lineup.starting_xi]
                )
                execution_status["verified"] = verified
                if not verified:
                    execution_status["success"] = False
                    execution_status["error"] = v_details.get("error", "عدم تطابق التشكيلة الحية مع المقترحة")
                    self.notifier.send_message(
                        f"⚠️ <b>تحذير التحقق الحي: تم إرسال التشكيلة لكن التحقق أظهر عدم تطابق!</b>\n\n"
                        f"• التفاصيل: {v_details.get('error')}\n"
                        f"يرجى فتح التطبيق والتأكد من اعتماد التغييرات."
                    )
        else:
            execution_status["transfers"] = {"status": "simulated", "success": True}
            execution_status["lineup"] = {"status": "simulated", "success": True}
            execution_status["success"] = True

        # 8. Notify via Telegram if configured
        self.notifier.send_gameweek_summary(
            gw=next_gw,
            transfers=plan.transfers,
            lineup=plan.final_lineup,
            briefing_text=briefing,
            dry_run=dry_run,
            execution_status=execution_status
        )

        return GameweekPlanDTO(
            gameweek=next_gw,
            deadline=deadline,
            manager_name=manager_name,
            team_name=team_name,
            rank=rank,
            total_points=total_points,
            team_value=team_value,
            bank=plan.new_bank,
            free_transfers=free_transfers,
            chips_available=chips_available,
            current_squad=current_squad,
            all_players=enriched_players,
            plan=plan,
            briefing=briefing,
            dry_run=dry_run,
            execution_status=execution_status,
            press_conference_insights=list(nlp_insights.values()),
            press_wire=relevant_news[:10] if 'relevant_news' in locals() else [],
            leagues=team_status.get("leagues", [])
        )


