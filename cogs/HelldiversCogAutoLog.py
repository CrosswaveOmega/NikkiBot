import asyncio
import json
import datetime
import difflib
import re
from typing import Any, Dict, List, Optional, Tuple, Union
import io
import discord
from dateutil.rrule import MINUTELY, rrule
from discord.ext import commands, tasks
import os
import cogs.HD2 as hd2
from cogs.HD2.GameStatus import ApiStatus
from cogs.HD2.db import ServerHDProfile
from hd2api.models.ABC.model import BaseApiModel
from assetloader import AssetLookup

# import datetime
from bot import (
    TC_Cog_Mixin,
    TCBot,
)
from hd2api import WarStatus, hdml_parse, GetApiDirectSpaceStation

import gui
from utility import WebhookMessageWrapper as web
from bot.Tasks import TCTask, TCTaskManager


from pydantic import BaseModel, Field
from discord.utils import format_dt as fdt


from hd2api.builders import get_time_dh
from hd2api import (
    DiveharderAll,
    NewsFeedItem,
    PlanetStatus,
    GlobalResource,
    PlanetInfo,
    PlanetEvent,
    Campaign,
    SpaceStationStatus,
    Planet,
    GlobalEvent,
    SectorStates,
    PlanetAttack,
    PlanetActiveEffects,
    KnownPlanetEffect,
    build_planet_effect,
    build_all_regions,
)
from hd2api.models import Episode, EpisodePhase, PlanetRegion, PlanetRegionInfo

from hd2api.constants import faction_names, region_size_enums
from cogs.HD2.maths import maths
from cogs.HD2.diff_util import (
    get_geffect_place_id,
    process_planet_attacks,
    GameEvent,
    EventModes,
)
from utility.manual_load import load_json_with_substitutions
from utility.urltomessage import urltomessage

DAY_ONE = datetime.datetime(2024, 2, 8, 9, 0, 0, tzinfo=datetime.timezone.utc)


def ordinal(n):
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {
            1: "st",
            2: "nd",
            3: "rd",
        }.get(n % 10, "th")

    return f"{suffix}"


def calculate_real_timestamp(retrieval: datetime.datetime, fixhour: bool = True):
    elapsed = retrieval - DAY_ONE
    daycount = elapsed.days + 1

    hour = retrieval.hour
    minute = retrieval.minute
    # Extract the retrieved time/date
    if fixhour:
        hour = 9
        minute = 0

    # 12-hour clock
    ampm = "am" if hour < 12 else "pm"
    display_hour = hour % 12
    if display_hour == 0:
        display_hour = 12

    HH = display_hour
    MM = f"{minute:02d}"

    day = retrieval.day
    ext = ordinal(day)

    month = retrieval.strftime("%b")
    year = retrieval.year
    return f"Day #{daycount} {HH}:{MM}{ampm} {day}{ext} {month} {year}"


class SimplePlanet(BaseApiModel):
    index: Optional[int] = Field(alias="index", default=None)

    name: Optional[Union[str, Dict[str, Any]]] = Field(alias="name", default=None)

    owner: Optional[int] = Field(alias="owner", default=0)

    sector: Optional[str] = Field(alias="sector", default=None)

    waypoints: Optional[List[int]] = Field(alias="waypoints", default=None)

    regenPerSecond: Optional[float] = Field(alias="regenPerSecond", default=None)

    def get_name(self, faction=True) -> str:
        """Get the name of the planet, along with occupying faction
        and planet index."""
        if not faction:
            return f"P#{self.index}: {self.name}"
        return f"P#{self.index}: {self.name}"

    @classmethod
    def from_planet_status(cls, planet_status: PlanetStatus):
        data_path: str = "./hd2json/planets/planets.json"

        with open(data_path, "r") as file:
            planets_data_json = json.load(file)

        pval = planets_data_json.get(str(planet_status.index), None)
        name = sector = "NA"

        if pval:
            name = pval["name"]
            sector = pval["sector"]
        else:
            name = f"Planet P#{planet_status.index}"

        return cls(
            index=int(planet_status.index),
            name=name,
            owner=planet_status.owner,
            sector=sector,
            waypoints=[],
            regenPerSecond=planet_status.regenPerSecond,
        )

    @classmethod
    def from_index(cls, index: int):
        data_path: str = "./hd2json/planets/planets.json"

        with open(data_path, "r") as file:
            planets_data_json = json.load(file)

        pval = planets_data_json.get(str(index), None)
        name = sector = "NA"
        if pval:
            name = pval["name"]
            sector = pval["sector"]

        return cls(
            index=int(index),
            name=name,
            owner=0,
            sector=sector,
            waypoints=[],
            regenPerSecond=0.0,
        )


class Events:
    """Class for event combination grouping."""

    def __init__(self) -> None:
        self.planet = None
        self.lastInfo: Dict[str, Any] = {}
        self.lastStatus: Dict[str, Any] = {}
        self.evt: List[GameEvent] = []
        self.trig: List[str] = []
        self.hdml = ""
        self.dispatch_texts = []
        self.globevt: List[GameEvent] = []
        self.daycount: List[GameEvent] = []
        self.ret = None
        self.apistatus: ApiStatus = None

    def add_event(
        self, event: GameEvent, key: str, apistatus: Optional[ApiStatus] = None
    ) -> None:
        self.evt.append(event)
        if apistatus:
            self.apistatus = apistatus
        if event.mode in [EventModes.NEW, EventModes.REMOVE]:
            self.ret = event.value.retrieved_at
            if event.place == "news":
                self.hdml += hdml_parse(event.value.message).replace("\n", " ")
                self.dispatch_texts.append(
                    hdml_parse(event.value.message).replace("\n", " ")
                )
            if event.place == "globalEvents":
                self.globevt.append(event)
            if event.place == "TimeMarchesOn":
                self.daycount.append(event)

        elif event.mode == EventModes.CHANGE:
            self.ret = event.value[0].retrieved_at

        if key not in self.trig:
            self.trig.append(key)


class PlanetEvents(Events):
    def __init__(self, planet: Planet) -> None:
        super().__init__()
        self.planet: Planet = planet
        self.planet_event: Optional[str] = None
        self.planet1: Optional[str] = None

    def invasion_check(self):
        if self.planet_event:
            if self.planet_event.eventType == 2:
                return True
        return False

    def get_links(self) -> Tuple[List[int], List[int]]:
        new, old = [], []
        if "waypoints" in self.lastInfo:
            for i, v in self.lastInfo["waypoints"].items():
                for t, ind in v.items():
                    if t == "new":
                        new.append(ind)
                    if t == "old":
                        old.append(ind)

        common = [elem for elem in new if elem in old]

        for c in common:
            if c in new:
                new.remove(c)
            if c in old:
                old.remove(c)

        return new, old

    def get_last_planet_owner(self) -> Tuple[int, int]:
        new, old = self.planet.owner, self.planet.owner
        if "owner" in self.lastStatus:
            if "old" in self.lastStatus["owner"]:
                old = self.lastStatus["owner"]["old"]
            if "new" in self.lastStatus["owner"]:
                new = self.lastStatus["owner"]["new"]
        return new, old

    def update_planet(
        self, value: Tuple[SimplePlanet, Dict[str, Any]], place: str
    ) -> None:
        v, _ = value
        if place == "planets":
            self.lastStatus = _
            self.planet.owner = v.owner
            self.planet.regenPerSecond = v.regenPerSecond
            self.ret = v.retrieved_at
        elif place == "planetInfo":
            self.lastInfo = _
            self.planet.waypoints = v.waypoints
            self.ret = v.retrieved_at

    def add_event(self, event: GameEvent, key: str) -> None:
        self.evt.append(event)
        if event.mode in [EventModes.NEW, EventModes.REMOVE]:
            self.ret = event["value"].retrieved_at
            if event["place"] == "planetevents":
                self.planet_event = event["value"]

        elif event.mode == EventModes.CHANGE:
            self.ret = event["value"][0].retrieved_at

        if key not in self.trig:
            self.trig.append(key)


class SectorEvents(Events):
    def __init__(self, planet: SectorStates) -> None:
        super().__init__()
        self.planet: SectorStates = planet
        self.planet_event = None


class GeneralEvents(Events):
    def __init__(self) -> None:
        super().__init__()
        self.planet = None
        self.hdml = ""


faction_dict = {1: "Human", 2: "Terminid", 3: "Automaton", 4: "Illuminate"}


class Batch:
    def __init__(self, batch_id: str) -> None:
        self.batch_id: str = batch_id
        self.time: datetime.datetime = datetime.datetime.now()
        self.planets: Dict[str, PlanetEvents] = {}
        self.hd2: Dict[str, Any] = load_json_with_substitutions(
            "./assets/json", "logreasons.json", {}
        )
        self.general: GeneralEvents = GeneralEvents()
        self.sector: Dict[str, SectorEvents] = {}

    def add_event(
        self,
        event: GameEvent,
        planet_name: Optional[str],
        key: str,
        planet: Optional[Planet],
        sector_name: Optional[str],
        apistatus: ApiStatus,
    ) -> None:
        gui.gprint(key)
        if sector_name is not None:
            if sector_name not in self.sector:
                self.sector[sector_name] = SectorEvents(planet)
            self.sector[sector_name].add_event(event, key)
        elif planet_name is not None:
            if planet_name not in self.planets:
                self.planets[planet_name] = PlanetEvents(planet)
            self.planets[planet_name].add_event(event, key)
        else:
            self.general.add_event(event, key, apistatus)

    def update_planet(
        self, planet_name: str, value: Tuple[Any, Dict[str, Any]], place: str
    ) -> None:
        if planet_name in self.planets:
            self.planets[planet_name].update_planet(value, place)

    def process_event(self, event: GameEvent, apistatus: ApiStatus) -> None:
        mode: EventModes = event.mode
        place: str = event.place
        value: Any = event.value
        planet_name_source: Optional[str] = None
        sector_name: Optional[str] = None
        planet: Optional[Planet] = None

        key: str = f"{place}_{mode}"

        if place in ["campaign", "planetevents"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
            planet = SimplePlanet.from_index(va.planetIndex)
            # planet = apistatus.planets.get(int(value.planetIndex), None)
            if planet:
                planet_name_source = planet.get_name(False)

        if place in ["planets", "planetInfo"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
            # planet = apistatus.planets.get(int(va.index), None)
            planet = SimplePlanet.from_index(va.index)
            if planet:
                planet_name_source = planet.get_name(False)

        if place in ["planetEffects"]:
            va: PlanetActiveEffects = value
            if mode == EventModes.CHANGE:
                va, _ = value
            # planet = apistatus.planets.get(int(va.index), None)
            planet = SimplePlanet.from_index(va.index)
            if planet:
                planet_name_source = planet.get_name(False)

        if place in ["regions"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
            # planet = apistatus.planets.get(int(va.index), None)

            planet = SimplePlanet.from_index(va.planetIndex)
            if planet:
                planet_name_source = planet.get_name(False)

        if place in ["sectors"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
            planet = va
            if planet:
                sector_name = va.name

        if place in ["station"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
            if va.planetIndex:
                planet = SimplePlanet.from_index(va.planetIndex)
                # planet = apistatus.planets.get(int(value.planetIndex), None)
                if planet:
                    planet_name_source = planet.get_name(False)
        if place in ["news"]:
            pass
        if place in ["planetAttacks"]:
            pass

        if place in ["globalEvents"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value
        if place in ["TimeMarchesOn"]:
            va = value
            if mode == EventModes.CHANGE:
                va, _ = value

        self.add_event(event, planet_name_source, key, planet, sector_name, apistatus)

        if mode == EventModes.CHANGE and place != "sectors":
            self.update_planet(planet_name_source, value, place)
        if mode == EventModes.CHANGE and place == "sectors":
            pass

    async def format_combo_text(
        self,
        ctype: str,
        planet_data: PlanetEvents,
        ctext: List[List[str]],
        alls=None,
        statics=None,
    ) -> List[str]:
        targets: List[str] = []
        data_path: str = "./hd2json/planets/planets.json"

        with open(data_path, "r") as file:
            planets_data_json = json.load(file)

        if ctype in ["mo new", "mo remove"]:
            for event in planet_data.globevt:
                if event.mode == EventModes.NEW or event.mode == EventModes.REMOVE:
                    value: GlobalEvent = event.value
                    aid = value.assignmentId32
                    if aid:
                        mo_id = planet_data.apistatus.all_cache.mo_cache.get_tag(
                            aid, value.retrieved_at
                        )

                        episode, phase = (
                            planet_data.apistatus.warall.episodes.lookup_episode(
                                value.id32
                            )
                        )
                        epname = "EPISODENAME"
                        phasename = "PHASENAME"
                        if episode:
                            epname = str(episode.title or episode.id32)
                        if phase:
                            phasename = str(phase.intro_title or phase.id32)
                        if event.mode == EventModes.NEW:
                            target = f"Major Order | {mo_id} {epname}-{phasename} is issued | Objective: ADDME"
                        if event.mode == EventModes.REMOVE:
                            target = f"Major Order | {mo_id} {epname}-{phasename} is [won/failed] | Objective: ADDME"

                        target += f" ({custom_strftime(planet_data.ret)})"
                        targets.append(target)
        elif ctype in ["time marches on"]:
            for event in planet_data.daycount:
                if event.mode == EventModes.NEW:
                    value: GlobalEvent = event.value

                    # Get number of days between retrieval and
                    # Day #1 9:00am 8th Feb 2024 UTC
                    # aid = value.assignmentId32

                    retrieval = value.retrieved_at.astimezone(datetime.timezone.utc)

                    # Number of complete 24-hour periods since Day #1 9:00 AM UTC.
                    # Day #1 itself is 2024-02-08 09:00 UTC.

                    realtarget = calculate_real_timestamp(retrieval)
                    target = (
                        "Time marches on, and the age of a new king draws nearer...\n"
                    )

                    target += realtarget + "\n"
                    target += f" ({custom_strftime(planet_data.ret)})"

                    targets.append(target)
        elif ctype in ["newlink", "destroylink"]:
            new, old = planet_data.get_links()
            links = new if ctype == "newlink" else old
            for i in links:
                target = (
                    ctext[1][0]
                    .replace("[TYPETEXT]", ctext[2][0])
                    .replace("[PLANET 0]", planet_data.planet.name)
                )
                target_name = f"P#{i}"
                if str(i) in planets_data_json:
                    target_name = planets_data_json[str(i)]["name"]
                target = target.replace("[PLANET 1]", target_name)
                target = target.replace("[SECTOR 1]", planet_data.planet.sector)
                target = target.replace(
                    "[FACTION]",
                    faction_dict.get(planet_data.planet.owner, "UNKNOWN")
                    + str(planet_data.planet.owner),
                )
                target += f" ({custom_strftime(planet_data.ret)})"
                targets.append(target)

        elif "region" in ctype:
            for evt in planet_data.evt:
                if evt.mode == EventModes.CHANGE and evt.place == "regions":
                    info, dump = evt.value
                    ym = "region_siege_alter"
                    if "isAvailable" in dump:
                        if info.isAvailable:
                            ym = "region_siege_start"
                        elif not info.isAvailable and "owner" not in dump:
                            ym = "region_siege_end"
                        elif "owner" in dump:
                            ym = "region_siege_changehands"
                    elif "owner" in dump:
                        if (
                            dump["owner"]["new"] != None
                            and dump["owner"]["old"] != None
                        ):
                            ym = "region_siege_changehands"
                    ctext = alls[ym]
                    target = (
                        ctext[1][0]
                        .replace("[TYPETEXT]", ctext[2][0])
                        .replace("[PLANET 0]", planet_data.planet.name)
                    )
                    target = target.replace("[SECTOR 1]", planet_data.planet.sector)

                    target += f" ({custom_strftime(planet_data.ret)})"
                    if ym == "region_siege_start":
                        thisowner = 1
                        if info.owner is not None:
                            thisowner = info.owner

                        else:
                            thisowner = planet_data.planet.owner

                        target = target.replace(
                            "[FACTION]",
                            faction_dict.get(1, "UNKNOWN"),
                        )

                    else:
                        if info.owner is not None:
                            target = target.replace(
                                "[FACTION]",
                                faction_dict.get(info.owner, "UNKNOWN"),
                            )
                        else:
                            target = target.replace(
                                "[FACTION]",
                                faction_dict.get(planet_data.planet.owner, "UNKNOWN"),
                            )
                    target = target.replace("[RegionIndex]", str(info.regionIndex))
                    target = target.replace("[RegionName]", str(info.name))
                    target = target.replace(
                        "[RegionSize]",
                        region_size_enums.get(info.regionSize, "UnknownSize"),
                    )

                    targets.append(target)

        elif "planet_effect" in ctype:
            endv = ctype.split("_")[-1]
            # ctype="planet_effect_add_P#186-1375"

            endv = ctype.split("_")[-1]
            m = re.match(r"^P#(\d+)-(\d+)$", endv)
            print(ctype, m)
            if m:
                planet_index = int(m.group(1))
                galactic_effect_id = int(m.group(2))

            for evt in planet_data.evt:
                if evt.mode == EventModes.NEW and evt.place == "planetEffects":
                    act_effect: PlanetActiveEffects = evt.value
                    if galactic_effect_id != int(act_effect.galacticEffectId):
                        continue
                    ym = "planet_effect_add"
                    built_effect = build_planet_effect(
                        statics.effectstatic, act_effect.galacticEffectId
                    )
                    if "(enemies)" in built_effect.name.lower():
                        ym = "planet_effect_assault_division_add"
                    ctext = alls[ym]
                    target = (
                        ctext[1][0]
                        .replace("[TYPETEXT]", ctext[2][0])
                        .replace("[PLANET 0]", planet_data.planet.name)
                    )
                    if act_effect.place_id:
                        target = target.replace("UVAR", act_effect.place_id)
                    target = target.replace(
                        "[PLANET EFFECT NAME]", built_effect.name or "NAME UNKNOWN"
                    )

                    target = target.replace(
                        "[PLANET EFFECT DESC]",
                        built_effect.description or "NAME UNKNOWN",
                    )
                    target += f" ({custom_strftime(planet_data.ret)})"
                    if target not in targets:
                        targets.append(target)
                if evt.mode == EventModes.REMOVE and evt.place == "planetEffects":
                    act_effect: PlanetActiveEffects = evt.value
                    if galactic_effect_id != int(act_effect.galacticEffectId):
                        continue
                    ym = "planet_effect_remove"
                    built_effect = build_planet_effect(
                        statics.effectstatic, act_effect.galacticEffectId
                    )
                    if "(enemies)" in built_effect.name.lower():
                        ym = "planet_effect_assault_division_remove"
                    ctext = alls[ym]
                    target = (
                        ctext[1][0]
                        .replace("[TYPETEXT]", ctext[2][0])
                        .replace("[PLANET 0]", planet_data.planet.name)
                    )
                    if act_effect.place_id:
                        target = target.replace("UVAR", act_effect.place_id)
                    built_effect = build_planet_effect(
                        statics.effectstatic, act_effect.galacticEffectId
                    )
                    target = target.replace(
                        "[PLANET EFFECT NAME]", built_effect.name or "NAME UNKNOWN"
                    )

                    target = target.replace(
                        "[PLANET EFFECT DESC]",
                        built_effect.description or "NAME UNKNOWN",
                    )
                    target += f" ({custom_strftime(planet_data.ret)})"
                    if target not in targets:
                        targets.append(target)
                    # targets.append(target)

        elif planet_data.planet is not None:
            target = (
                ctext[1][0]
                .replace("[TYPETEXT]", ctext[2][0])
                .replace("[PLANET 0]", planet_data.planet.name)
            )
            target = target.replace("[SECTOR 1]", planet_data.planet.sector)
            if (
                ctype == "defense start" or ctype == "invasion start"
            ) and planet_data.planet_event:
                target = target.replace(
                    "[FACTION]",
                    faction_dict.get(planet_data.planet_event.race, "UNKNOWN"),
                )
            else:
                target = target.replace(
                    "[FACTION]", faction_dict.get(planet_data.planet.owner, "UNKNOWN")
                )
            target += f" ({custom_strftime(planet_data.ret)})"
            if "DSS_EFFECT" in target:
                for evt in planet_data.evt:
                    if evt.mode == EventModes.CHANGE and evt.place == "station":
                        info, dump = evt.value
                        if "activeEffectIds" in dump:
                            gui.gprint(dump)
                            # combinations.append("dss effect")
                            target = await self.format_dss(target, info.id32)

            targets.append(target)
        else:
            out = ctext[1][0]
            target = ctext[1][0].replace("[TYPETEXT]", ctext[2][0])
            if "HDML" in target:
                target = target.replace("[HDML]", planet_data.hdml)
            target += f" ({custom_strftime(planet_data.ret)})"
            targets.append(target)
        return targets

    async def format_dss(self, t: str, id=749875195):
        station = await GetApiDirectSpaceStation(id)
        mode = "ends"
        effect = "()"
        endeffect = ""
        endsec = 0
        for tact in station.tacticalActions:
            if tact.status == 2:
                effect = tact.name or "UNKNOWN"
                mode = "starts"
            elif tact.status == 3:
                if tact.statusExpireAtWarTimeSeconds > endsec:
                    endsec = tact.statusExpireAtWarTimeSeconds
                endeffect = tact.name or "UNKNOWN"
        modetext = "stops"
        if mode == "starts":
            t = t.replace("[DSS_EFFECT]", effect)
            modetext == "is activated"
        elif mode == "ends":
            t = t.replace("[DSS_EFFECT]", endeffect)

        t = t.replace("[DSS_EFFECT_MODE]", mode)
        return t

    def format_combo_text_generic(
        self, ctype: str, planet_data: GeneralEvents, ctext: List[List[str]]
    ) -> List[str]:
        targets: List[str] = []

        target = (
            ctext[1][0]
            .replace("[TYPETEXT]", ctext[2][0])
            .replace("[PLANET 0]", planet_data.planet.name)
        )
        target = target.replace("[SECTOR 1]", planet_data.planet.sector)
        if ctype == "defense start" and planet_data.planet_event:
            target = target.replace(
                "[FACTION]",
                faction_dict.get(planet_data.planet_event.race, "UNKNOWN"),
            )
        else:
            target = target.replace(
                "[FACTION]", faction_dict.get(planet_data.planet.owner, "UNKNOWN")
            )
        target += f" ({custom_strftime(planet_data.ret)})"
        targets.append(target)
        return targets

    async def combo_checker(self, apistatus) -> List[str]:
        """Check for event combos"""
        combos: List[str] = []

        for planet_data in self.planets.values():
            # Start checking all planet events.
            trigger_list: List[str] = planet_data.trig

            gui.gprint(trigger_list)
            combo: List[str] = self.check_planet_trigger_combinations(
                trigger_list, planet_data
            )
            if combo:
                for c in combo:
                    if c in self.hd2 or "planet_effect" in c:
                        target = c
                        if "planet_effect_add" in c:
                            target = "planet_effect_add"
                        if "planet_effect_remove" in c:
                            target = "planet_effect_remove"

                        text: List[str] = await self.format_combo_text(
                            c,
                            planet_data,
                            self.hd2[target],
                            self.hd2,
                            statics=apistatus.statics,
                        )
                        combos.extend(text)
                    else:
                        combos.append(str(c))

        for sector_data in self.sector.values():
            trigger_list: List[str] = sector_data.trig
            combos.append(str(sector_data.planet.name) + ":" + ",".join(trigger_list))

            combo: List[str] = self.check_sector_trig_combinations(
                trigger_list, sector_data
            )
            if combo:
                for c in combo:
                    if c in self.hd2:
                        text: List[str] = await self.format_combo_text(
                            c, sector_data, self.hd2[c]
                        )
                        combos.extend(text)
                    else:
                        combos.append(str(c))

        if self.general.evt:
            general = self.general
            trig = general.trig
            combo: List[str] = self.check_generic_trig_combinations(trig, general)
            if combo:
                for c in combo:
                    if c in self.hd2:
                        text: List[str] = await self.format_combo_text(
                            c, general, self.hd2[c]
                        )
                        combos.extend(text)
                    else:
                        combos.append(str(c))

        return combos

    def contains_all_values(
        self, input_list: List[str], target_list: List[str]
    ) -> bool:
        for value in target_list:
            if value not in input_list:
                return False
        return True

    def check_planet_trigger_combinations(
        self, trigger_list: List[str], planet_data: PlanetEvents
    ) -> List[str]:
        """Get a list of valid "combos", game events that happen when certain status elements
        are added/removed/changed at the same time."""
        planet: Planet = planet_data.planet
        combinations: List[str] = []

        if "planetEffects_EventModes.NEW" in trigger_list:
            for evt in planet_data.evt:
                gui.gprint(evt.mode, evt.place, evt.value)
                if evt.mode == EventModes.NEW and evt.place == "planetEffects":
                    # if "planet_effect_add" not in combinations:
                    string = (
                        f"P#{planet_data.planet.index}-{evt.value.galacticEffectId}"
                    )
                    inp = f"planet_effect_add_{string}"
                    if inp not in combinations:
                        combinations.append(inp)

                    gui.gprint(combinations, evt.mode, evt.place, evt.value)
        if "planetEffects_EventModes.REMOVE" in trigger_list:
            for evt in planet_data.evt:
                gui.gprint(evt.mode, evt.place, evt.value)
                if evt.mode == EventModes.REMOVE and evt.place == "planetEffects":
                    # if "planet_effect_remove" not in combinations:
                    # many planetEffects per planet.
                    string = (
                        f"P#{planet_data.planet.index}-{evt.value.galacticEffectId}"
                    )
                    inp = f"planet_effect_remove_{string}"
                    if inp not in combinations:
                        combinations.append(inp)
                    # combinations.append("planet_effect_remove")
                    gui.gprint(combinations, evt.mode, evt.place, evt.value)
        if (
            "planets_EventModes.CHANGE" in trigger_list
            and "campaign_EventModes.REMOVE" not in trigger_list
        ):
            if planet and planet.owner != 1:
                new, old = planet_data.get_last_planet_owner()
                if old != new:
                    combinations.append("planet flip")

        if self.contains_all_values(
            trigger_list, ["campaign_EventModes.NEW", "planetevents_EventModes.NEW"]
        ):
            if planet_data.invasion_check():
                combinations.append("invasion start")
            else:
                combinations.append("defense start")

        if self.contains_all_values(
            trigger_list,
            [
                "campaign_EventModes.REMOVE",
                "planetevents_EventModes.REMOVE",
                "planets_EventModes.CHANGE",
            ],
        ):
            if planet and planet.owner == 1:
                combinations.append("defense won")

        if (
            self.contains_all_values(
                trigger_list,
                ["campaign_EventModes.REMOVE", "planetevents_EventModes.REMOVE"],
            )
            and "planets_EventModes.CHANGE" not in trigger_list
        ):
            if planet_data.invasion_check():
                if (
                    planet_data.planet_event.health / planet_data.planet_event.maxHealth
                ) <= 0.05:
                    combinations.append("invasion won")
                else:
                    combinations.append("invasion lost")
            else:
                combinations.append("defense won")

        if self.contains_all_values(
            trigger_list,
            [
                "campaign_EventModes.REMOVE",
                "planetevents_EventModes.REMOVE",
                "planets_EventModes.CHANGE",
            ],
        ):
            if planet and planet.owner != 1:
                combinations.append("defense lost")

        if (
            "campaign_EventModes.NEW" in trigger_list
            and "planetevents_EventModes.NEW" not in trigger_list
        ):
            combinations.append("cstart")
        if (
            "campaign_EventModes.REMOVE" in trigger_list
            and "planetevents_EventModes.REMOVE" not in trigger_list
        ):
            combinations.append("cend")

        if self.contains_all_values(
            trigger_list, ["campaign_EventModes.REMOVE", "planets_EventModes.CHANGE"]
        ):
            if planet and planet.owner == 1:
                new, old = planet_data.get_last_planet_owner()
                if old != new:
                    combinations.append("planet won")

        if "planets_EventModes.CHANGE" in trigger_list:
            pass
            # combinations.append("pcheck")

        if "regions_EventModes.CHANGE" in trigger_list:
            for evt in planet_data.evt:
                gui.gprint(evt.mode, evt.place, evt.value)
                if evt.mode == EventModes.CHANGE and evt.place == "regions":
                    info, dump = evt.value
                    if "region" not in combinations:
                        # many regions per planet.
                        combinations.append("region")

                        gui.gprint(combinations, evt.mode, evt.place, evt.value)

        if "station_EventModes.CHANGE" in trigger_list:
            for evt in planet_data.evt:
                if evt.mode == EventModes.CHANGE and evt.place == "station":
                    info, dump = evt.value
                    if "planetIndex" in dump:
                        combinations.append("station move")
                    elif "activeEffectIds" in dump:
                        gui.gprint(dump)
                        combinations.append("dss effect")

        if any(
            value in trigger_list for value in ["planetInfo_EventModes.CHANGE"]
        ) and self.is_anew_link(planet, planet_data):
            combinations.append("newlink")

        if any(
            value in trigger_list for value in ["planetInfo_EventModes.CHANGE"]
        ) and self.is_destroyed_link(planet, planet_data):
            combinations.append("destroylink")

        return combinations if combinations else []

    def check_sector_trig_combinations(
        self, trigger_list: List[str], planet_data: SectorEvents
    ) -> List[str]:
        combinations: List[str] = []
        if "sectors_EventModes.CHANGE" in trigger_list:
            combinations.append("sector_state")

        return combinations if combinations else []

    def check_generic_trig_combinations(
        self, trigger_list: List[str], general: GeneralEvents
    ) -> Optional[List[str]]:
        combinations: List[str] = []
        if "news_EventModes.NEW" in trigger_list:
            combinations.append("dispatch new")
        if "globalEvents_EventModes.NEW" in trigger_list:
            combinations.append("mo new")
        if "globalEvents_EventModes.REMOVE" in trigger_list:
            combinations.append("mo remove")
        if "TimeMarchesOn_EventModes.NEW" in trigger_list:
            combinations.append("time marches on")

        return combinations if combinations else None

    def is_anew_link(self, planet: Planet, target_planet: PlanetEvents) -> bool:
        if target_planet:
            new, old = target_planet.get_links()
            if new:
                return True
        return False

    def is_destroyed_link(self, planet: Planet, target_planet: PlanetEvents) -> bool:
        if target_planet:
            new, old = target_planet.get_links()
            if old:
                return True
        return False


def check_platform():
    if os.name == "nt":
        return "%#I:%M%p UTC {S} %b %Y"
    return "%-I:%M%p UTC {S} %b %Y"


def suffix(d):
    return {1: "st", 2: "nd", 3: "rd"}.get(d % 20, "th")


def custom_strftime(t):
    format = "%#I:%M%p UTC {S} %b %Y"
    out = t.strftime(format).replace("{S}", str(t.day) + ordinal(t.day))
    out = out.replace("AM", "am")
    out = out.replace("PM", "pm")
    return out


def getColor(owner):
    if owner == 2:
        return 0xEF8E20
    elif owner == 3:
        return 0xEF2020
    elif owner == 1:
        return 0x79E0FF
    return 0x960096


colors = {
    "automaton": 0xFE6D72,  # Red
    "terminids": 0xFFC100,  # Yellow
    "humans": 0x009696,  # Cyan-like color
    "illuminate": 0x960096,
}

colors2 = {
    "automaton": 0xEF2020,  # Red
    "terminids": 0xEF8E20,  # Yellow
    "humans": 0x79E0FF,  # Cyan-like color
    "illuminate": 0x960096,
}

inds2 = {
    "automaton": 3,  # Red
    "terminids": 2,  # Yellow
    "humans": 1,  # Cyan-like color
    "illuminate": 4,
}


class Embeds:
    @staticmethod
    def dump_extras(
        campaign: BaseApiModel,
        mode="started",
        item: GameEvent = None,
        diff: Optional[Dict[str, any]] = None,
    ) -> discord.Embed:
        extra_fields = list(campaign.model_extra.keys())

        json_dump = json.dumps(
            campaign.model_dump(mode="json"),
            separators=(",", ":"),
            default=str,
        )[:256]
        emb = discord.Embed(
            title=f"{item.place} Extras detected {mode}",
            description=f"Extras detected logged!  \n```{json_dump}```    ",
            timestamp=campaign.retrieved_at,
            color=0x009696,
        )
        emb.add_field(name="Extra Fields", value=",".join(extra_fields))
        for d in extra_fields[:20]:
            emb.add_field(name=f"{d}"[:100], value=str(campaign.model_extra[d])[:512])

        emb.set_author(name=f"Extra Fields {item.place}-{str(mode)}")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def campaignLogEmbed(
        campaign: Campaign, planet: Optional[Planet], mode="started"
    ) -> discord.Embed:
        strc = hd2.embeds.create_campaign_str(campaign)
        name, sector = campaign.planetIndex, None
        color = 0x009696
        if planet:
            name, sector = planet.get_name(False), planet.sector
            color = colors.get(planet.currentOwner.lower(), 0x009696)

        emb = discord.Embed(
            title=f"{name} Campaign {mode}",
            description=f"A campaign has {mode} for **{name}**, in sector **{sector}**.\n{strc}\nTimestamp:{fdt(campaign.retrieved_at, 'F')}",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        emb.set_author(name=f"Campaign {mode}.")
        emb.set_footer(text=f"{strc},{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def deadzoneWarningEmbed(campaign: BaseApiModel, mode="started") -> discord.Embed:
        emb = discord.Embed(
            title="DEADZONE DETECTED",
            description=f"A likely deadzone was {mode}!\nTimestamp:{fdt(campaign.retrieved_at, 'F')}",
            timestamp=campaign.retrieved_at,
            color=0xFF0000,
        )
        emb.set_author(name="DEADZONE WARNING.")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def timetravelWarningEmbed(
        campaign: BaseApiModel, mode="started", item: Any = None
    ) -> discord.Embed:
        emb = discord.Embed(
            title="TIME TRAVEL DETECTED",
            description=f"The returned internal war time has rolled back to a state about {item['game_time'] - campaign.time} seconds prior. \n For the sake of everyone's sanity, the autolog will skip updating this round.\nTimestamp:{fdt(campaign.retrieved_at, 'F')},\n New WT:{campaign.time}",
            timestamp=campaign.retrieved_at,
            color=0xFF0000,
        )
        emb.set_author(name="TIME TRAVEL WARNING.")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def planetAttackEmbed(
        atk: PlanetAttack, planets: Dict[int, Planet], mode="started"
    ):
        source = planets.get(atk.source, None)
        target = planets.get(atk.target, None)
        source_name = atk.source
        target_name = atk.target
        if source:
            source_name = source.get_name(False)
        if target:
            target_name = target.get_name(False)
        emb = discord.Embed(
            title=f"Planet Attack {mode}",
            description=f"An attack has {mode} from {source_name} to {target_name}.   \nTimestamp:{fdt(atk.retrieved_at, 'F')}",
            timestamp=atk.retrieved_at,
            color=0x707CC8 if mode == "started" else 0xC08888,
        )
        emb.set_author(name=f"Planet Attack {mode}.")
        emb.set_footer(text=f"{custom_strftime(atk.retrieved_at)}")
        return emb

    @staticmethod
    def planetAttacksEmbed(
        atks: List[GameEvent], planets: Dict[int, Planet], mode="started"
    ):
        strings = []
        if mode == EventModes.ADDED:
            mode = "added"
        elif mode == EventModes.REMOVED:
            mode = "removed"

        timestamp = discord.utils.utcnow()
        for atkv in atks.value:
            atk = atkv.value
            source = planets.get(atk.source, None)
            target = planets.get(atk.target, None)
            source_name = atk.source
            target_name = atk.target
            if source:
                source_name = source.get_name(False)
            if target:
                target_name = target.get_name(False)
            string = f"Attack {mode}: {source_name} to {target_name}."
            strings.append(string)
            timestamp = atk.retrieved_at
        emb = discord.Embed(
            title="Planet Attacks",
            description="\n".join([f"* {s}" for s in strings]),
            timestamp=timestamp,
            color=0x707CC8 if mode == EventModes.ADDED else 0xC08888,
        )
        emb.set_author(name=f"Planet Attack {mode}.")
        emb.set_footer(text=f"{custom_strftime(timestamp)}")
        return emb

    @staticmethod
    def planeteventsEmbed(
        campaign: PlanetEvent, planet: Optional[Planet], mode="started"
    ) -> discord.Embed:
        name, sector = campaign.planetIndex, None
        color = 0x009696
        if planet:
            name, sector = planet.get_name(False), planet.sector
        emb = discord.Embed(
            title=f"Planet {name} Event {mode}",
            description=f"A new event has {mode} for {name}, in sector {sector}.   \nTimestamp:{fdt(campaign.retrieved_at, 'F')}",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        emb.add_field(name="Event Details", value=campaign.long_event_details())
        emb.set_author(name=f"Planet Event {mode}.")
        emb.set_footer(
            text=f"EID:{campaign.id}, {custom_strftime(campaign.retrieved_at)}"
        )
        return emb

    @staticmethod
    def planeteffectsEmbed(
        campaign: PlanetActiveEffects,
        planet: Optional[Planet],
        effectid: Optional[KnownPlanetEffect],
        place_id: str = "",
        mode="started",
    ) -> discord.Embed:
        name, sector = campaign.index, None
        color = 0x009696
        if planet:
            name, sector = planet.get_name(False), planet.sector
            color = colors2.get(planet.currentOwner.lower(), 0x009696)
        emb = discord.Embed(
            title=f"Planet {name} Effect {mode}",
            description=f"An Effect was {mode} for {name}, in sector {sector}.\n\n Timestamp:{fdt(campaign.retrieved_at, 'F')}",
            timestamp=campaign.retrieved_at,
            color=color,
        )

        emb.add_field(name="Galactic Effect ID", value=f"{campaign.galacticEffectId}")
        if effectid:
            emb.add_field(
                name=f"{effectid.name}", value=f"{effectid.description[:100]}"
            )
        if place_id:
            emb.add_field(name=f"Place Id", value=f"{place_id}", inline=False)
        emb.set_author(name=f"Planet Effect {mode}.")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def globalEventEmbed(
        evt: GlobalEvent,
        mode="started",
        footerchanges="",
        moid="",
        currstat: ApiStatus = None,
    ) -> discord.Embed:
        globtex = ""
        title = ""
        if evt.title:
            mes = hdml_parse(evt.title)
            globtex += f"### {mes}\n"
        if evt.message:
            mes = hdml_parse(evt.message)
            globtex += f"{mes}\n\n"
        emb = discord.Embed(
            title=f"Global Event {mode}",
            description=f"A global event has {mode}.\n{globtex}",
            timestamp=evt.retrieved_at,
            color=0x709C68,
        )
        emb.add_field(name="Event Details", value=evt.strout())
        emb.add_field(name="Timestamp", value=f"Timestamp:{fdt(evt.retrieved_at, 'F')}")
        if moid:
            emb.add_field(name="mo_id", value=f" {moid}", inline=False)
        if currstat:
            if evt.effectIds:
                alleffects = ""
                for value in evt.effectIds:
                    effect = build_planet_effect(currstat.statics.effectstatic, value)
                    alleffects += str(effect.name) + "\n"
                emb.add_field(name="Effects", value=alleffects[:1024], inline=False)

            if evt.planetIndices:
                allplanets = ""
                for p in evt.planetIndices:
                    planet = currstat.planets.get(p, None)
                    if planet:
                        allplanets += planet.get_name() + "\n"
                emb.add_field(name="Planets", value=allplanets[:1024], inline=False)
        emb.set_author(name=f"Global Event {mode}.")
        emb.set_footer(
            text=f"{footerchanges},EID:{evt.eventId}, {custom_strftime(evt.retrieved_at)}"
        )
        return emb

    @staticmethod
    def resourceEmbed(
        evt: GlobalResource, mode="started", footerchanges=""
    ) -> discord.Embed:
        emb = discord.Embed(
            title=f"Global Resource {mode}",
            description=f"A global Resource was {mode}.\n It's id32 is **{evt.id32}**\n `{evt.currentValue}/{evt.maxValue}`",
            timestamp=evt.retrieved_at,
            color=0xAC50FE,
        )

        emb.add_field(name="Timestamp", value=f"Timestamp:{fdt(evt.retrieved_at, 'F')}")
        emb.set_author(name=f"Global Resource {mode}.")
        emb.set_footer(
            text=f"{footerchanges},RID:{evt.id32}, {custom_strftime(evt.retrieved_at)},flags={evt.flags}"
        )
        return emb

    @staticmethod
    def spaceStationEmbed(
        evt: SpaceStationStatus, dump: Dict[str, Any], status: ApiStatus, mode="started"
    ) -> discord.Embed:
        name, sector = "Space Station", None
        specialtext = ""
        color = 0x02A370
        emb = discord.Embed(
            title=f"{name} Field Change",
            description=f"Updates for Space Station {evt.id32}.\n",
            timestamp=evt.retrieved_at,
            color=color,
        )

        if "currentElectionEndWarTime" in dump:
            start = get_time_dh(status.warall)
            exp = start + datetime.timedelta(seconds=evt.currentElectionEndWarTime)
            emb.add_field(name="New Election Period End Time", value=fdt(exp, "F"))
        if "planetIndex" in dump:
            planet = status.planets.get(evt.planetIndex)
            emb.add_field(name="Planet", value=planet.get_name())
        if "flags" in dump:
            emb.add_field(name="Flag", value=evt.flags)
        if "activeEffectIds" in dump:
            ids = f"`[{', '.join(map(str, evt.activeEffectIds))}]`"
            emb.add_field(name="Active Effect IDs", value=ids, inline=False)

        emb.add_field(name="Timestamp", value=f"Timestamp:{fdt(evt.retrieved_at, 'F')}")
        emb.set_author(name=f"Station {evt.id32}")
        emb.set_footer(text=f"{custom_strftime(evt.retrieved_at)}")
        return emb

    @staticmethod
    def RegionEmbed_PlanetRegion(
        campaign: "PlanetRegion",
        planet: Optional["Planet"] = None,
        mode: str = "started",
    ) -> discord.Embed:
        """
        Generate a Discord embed representing the state of a region on a planet from PlanetRegion data.
        """
        name = "Unknown Planet"
        sector = "Unknown Sector"
        color = 0x8C90B0
        specialtext = ""

        if planet:
            name = planet.get_name(False)
            sector = planet.sector or "N/A"
            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)

        embed = discord.Embed(
            title=f"{name} Region Report",
            description=f"Status **{mode}** for {name}, in sector {sector}.{specialtext}",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        gui.gprint(campaign)

        field_map = {
            "Planet Index": campaign.planetIndex,
            "Region Index": campaign.regionIndex,
            "Owner Faction": campaign.owner,
            "Health": campaign.health,
            "Regen Rate": campaign.regenPerSecond,
            "Availability Factor": campaign.availabilityFactor,
            "Is Available": campaign.isAvailable,
            "Active Players": campaign.players,
        }

        for field_name, value in field_map.items():
            embed.add_field(name=field_name, value=str(value), inline=True)

        embed.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        embed.set_author(name="Region Value Change")
        embed.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")

        return embed

    @staticmethod
    def RegionEmbed_PlanetRegionInfo(
        campaign: "PlanetRegionInfo",
        planet: Optional["Planet"] = None,
        mode: str = "started",
    ) -> discord.Embed:
        """
        Generate a Discord embed representing the info of a region on a planet from PlanetRegionInfo data.
        """
        name = "Unknown Planet"
        sector = "Unknown Sector"
        color = 0x8C90B0
        specialtext = ""

        if planet:
            name = planet.get_name(False)
            sector = planet.sector or "N/A"
            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)

        embed = discord.Embed(
            title=f"{name} Region Report",
            description=f"Status **{mode}** for {name}, in sector {sector}.{specialtext}",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        gui.gprint(campaign)

        field_map = {
            "Planet Index": campaign.planetIndex,
            "Region Index": campaign.regionIndex,
            "Settings Hash": campaign.settingsHash,
            "Max Health": campaign.maxHealth,
            "Region Size": campaign.regionSize,
            "Flags": campaign.flags,
            "Damage Multiplier": campaign.damageMultiplier,
        }

        for field_name, value in field_map.items():
            embed.add_field(name=field_name, value=str(value), inline=True)

        embed.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        embed.set_author(name="Region Info Report")
        embed.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")

        return embed

    @staticmethod
    def RegionEmbed_Planet_Generic(
        campaign: "PlanetRegionInfo",
        planet: Optional["Planet"] = None,
        mode: str = "started",
    ) -> discord.Embed:
        """
        Generate a Discord embed representing the info of a region on a planet from PlanetRegionInfo data.
        """
        name = "Unknown Planet"
        sector = "Unknown Sector"
        color = 0x8C90B0
        specialtext = ""

        if planet:
            name = planet.get_name(False)
            sector = planet.sector or "N/A"
            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)

        embed = discord.Embed(
            title=f"{name} Region Report",
            description=f"Status **{mode}** for {name}, in sector {sector}.{specialtext}",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        gui.gprint(campaign)

        field_map = {
            "Planet Index": campaign.planetIndex,
            "Region Index": campaign.regionIndex,
            "Settings Hash": campaign.settingsHash,
            "Max Health": campaign.maxHealth,
            "Region Size": campaign.regionSize,
            "Flags": campaign.flags,
            "Damage Multiplier": campaign.damageMultiplier,
        }

        for field_name, value in field_map.items():
            embed.add_field(name=field_name, value=str(value), inline=True)

        embed.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        embed.set_author(name="Region Info Report")
        embed.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")

        return embed

    @staticmethod
    def dumpEmbedRegion(
        campaign: Union["PlanetRegion", "PlanetRegionInfo"],
        dump: Dict[str, Any],
        planet: Optional["Planet"] = None,
        mode: str = "started",
    ) -> discord.Embed:
        """
        Generate a Discord embed summarizing differences in region data,
        with each changed field as its own embed field.
        """
        name = "Unknown Planet"
        sector = "Unknown Sector"
        color = 0x8C90B0
        specialtext = ""

        # Set name, sector, and color if planet data is provided
        if planet:
            name = planet.get_name(False)
            sector = planet.sector or "N/A"
            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)

        # Owner change color override
        if "owner" in dump:
            old_owner = dump["owner"].get("old", 5)
            new_owner = dump["owner"].get("new", 5)
            if old_owner is None:
                old_owner = inds2.get(planet.currentOwner.lower(), 0)
            if new_owner is None:
                new_owner = inds2.get(planet.currentOwner.lower(), 0)
            color = getColor(new_owner)
            specialtext += (
                f"\n* Owner: `{faction_names.get(old_owner, 'Unknown')}`"
                f" → `{faction_names.get(new_owner, 'Unknown')}`"
            )

        # Regen rate change description (LPH)
        if "regenPerSecond" in dump:
            old_rps = dump["regenPerSecond"].get("old", 0.0) or 0
            new_rps = dump["regenPerSecond"].get("new", 0.0) or 0
            if old_rps is None:
                old_rps = 0
            if new_rps is None:
                new_rps = 0
            old_lph = round(maths.dps_to_lph(old_rps), 3)
            new_lph = round(maths.dps_to_lph(new_rps), 3)
            specialtext += f"\n* Regen Rate: `{old_lph}` → `{new_lph}` LPH"
        rname = campaign.get("name", "None")
        rsize = campaign.get("regionSize", "UNKNOWNSIZE")
        embed = discord.Embed(
            title=f"Region {rname} in {name} Field Change",
            description=f"Stats **{mode}** for {name}'s {rname} (size  {rsize}), in sector {sector}.{specialtext}",
            timestamp=campaign.retrieved_at,
            color=color,
        )

        # Always show planet and region index if available
        planet_index = getattr(campaign, "planetIndex", "N/A")
        region_index = getattr(campaign, "regionIndex", "N/A")
        embed.add_field(name="Planet Index", value=str(planet_index), inline=True)
        embed.add_field(name="Region Index", value=str(region_index), inline=True)

        # Add each changed value as its own embed field
        for key, val in dump.items():
            if isinstance(val, dict) and "old" in val and "new" in val:
                old = val["old"]
                new = val["new"]

                embed.add_field(name=key, value=f"`{old}` → `{new}`", inline=True)
            else:
                embed.add_field(name=key, value=str(val), inline=True)

        embed.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        embed.set_author(name="Region Value  Change")
        embed.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")

        return embed

    @staticmethod
    def dumpEmbedPlanet(
        campaign: Union[PlanetStatus, PlanetInfo],
        dump: Dict[str, Any],
        planet: Optional[Planet],
        mode="started",
    ) -> discord.Embed:
        name, sector = "PLANET", None
        specialtext = ""
        color = 0x8C90B0
        if planet:
            name, sector = planet.get_name(False), planet.sector
            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)
        globtex = json.dumps(dump, default=str)
        if "owner" in dump:
            color = getColor(campaign.owner)
            old_owner = dump["owner"].get("old", 5)
            new_owner = dump["owner"].get("new", 5)
            specialtext += f"\n* Owner: `{faction_names.get(old_owner, 'er')}`->`{faction_names.get(new_owner, 'er')}`"
        if "regenPerSecond" in dump:
            old_decay = dump["regenPerSecond"].get("old", 99999)
            new_decay = dump["regenPerSecond"].get("new", 99999)
            old_decay = round(maths.dps_to_lph(old_decay), 3)
            new_decay = round(maths.dps_to_lph(new_decay), 3)
            specialtext += f"\n* Regen Rate: `{old_decay}`->`{new_decay}`"
        if "position" in dump:
            new_posx = dump["position"].get("x", {"new": 0}).get("new", 0)
            new_posy = dump["position"].get("y", {"new": 0}).get("new", 0)
            specialtext += f"\n*`{name} moves to X {campaign.position.x} Y {campaign.position.y} ({custom_strftime(campaign.retrieved_at)}`)"

        emb = discord.Embed(
            title=f"{name} Field Change",
            description=f"Stats {mode} for {name}, in sector {sector}.\n{specialtext}\n```{globtex[:3500]}```",
            timestamp=campaign.retrieved_at,
            color=color,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        emb.set_author(name="Planet Value Change")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def dumpEmbed(
        campaign: BaseApiModel, dump: Dict[str, Any], name: str, mode="started"
    ) -> discord.Embed:
        globtex = json.dumps(dump, default=str)
        emb = discord.Embed(
            title="UNSEEN API Change",
            description=f"Field changed for {name}\n```{globtex[:4000]}```",
            timestamp=campaign.retrieved_at,
            color=0x000054,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        emb.set_author(name="API Value Change")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def dumpEmbedNew(
        campaign: BaseApiModel, name: str, mode="started"
    ) -> discord.Embed:
        emb = discord.Embed(
            title=f"EXTRA CASE: {mode.capitalize()} of {name.capitalize()}",
            description=f"Field {mode.capitalize()} for {name.capitalize()}\n",
            timestamp=campaign.retrieved_at,
            color=0x000054,
        )
        embs = 0
        try:
            dump = campaign.model_dump()
            for i in ["retrieved_at", "time_delta"]:
                if i in dump:
                    dump.pop(i)
            for i, v in dump.items():
                emb.add_field(name=i.capitalize()[:50], value=str(v)[:200], inline=True)
                embs = embs + 1
                if embs >= 20:
                    break
        except Exception as e:
            emb.add_field(name="NEVER SEEN BEFORE!", value=f"")
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}"
        )
        emb.set_author(name="Something New Value Change")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")
        return emb

    @staticmethod
    def timeEmbed(campaign: WarStatus, name: str, mode="started") -> discord.Embed:
        # campaign.time is in seconds
        total_seconds = int(campaign.time)

        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60

        emb = discord.Embed(
            title="Time Marches on",
            description=(
                f"Time marches on, and the age of a new king draws nearer...\n"
                f"Wartime: Day #{days}, {hours:02d}:{minutes:02d}:{seconds:02d}"
            ),
            timestamp=campaign.retrieved_at,
            color=0x000054,
        )

        emb.add_field(
            name="Internal Game Time based on wartime:",
            value=(
                f"Day #{days}\n"
                f"{hours:02d} hours, "
                f"{minutes:02d} minutes, "
                f"{seconds:02d} seconds"
            ),
            inline=True,
        )
        emb.add_field(
            name="Current UNIX time",
            value=(calculate_real_timestamp(campaign.retrieved_at, fixhour=False)),
            inline=True,
        )
        emb.add_field(
            name="Timestamp",
            value=f"Timestamp:{fdt(campaign.retrieved_at, 'F')}",
            inline=False,
        )

        emb.set_author(name=f"The {name} day has changed...")
        emb.set_footer(text=f"{custom_strftime(campaign.retrieved_at)}")

        return emb

    @staticmethod
    def EpisodeEmbed(gamevent: GameEvent, mode="started") -> discord.Embed:
        newsfeed: NewsFeedItem = gamevent.value
        if mode == "Retired":
            if (gamevent.game_time - newsfeed.published) > 100000:
                return None

        title, desc = newsfeed.to_str()
        emb = discord.Embed(
            title=f"{title}",
            description=desc,
            timestamp=newsfeed.retrieved_at,
            color=0x222222,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(newsfeed.retrieved_at, 'F')}"
        )
        emb.set_author(
            name=f"{mode} episode from Super Earth at wartime {gamevent.game_time}"
        )
        emb.set_footer(text=f"{custom_strftime(newsfeed.retrieved_at)}")
        return emb

    @staticmethod
    def NewsFeedEmbed(
        newsfeed: NewsFeedItem, gamevent: GameEvent, mode="started"
    ) -> discord.Embed:
        if mode == "Retired":
            if (gamevent.game_time - newsfeed.published) > 100000:
                return None

        title, desc = newsfeed.to_str()
        emb = discord.Embed(
            title=f"{title}",
            description=desc,
            timestamp=newsfeed.retrieved_at,
            color=0x222222,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(newsfeed.retrieved_at, 'F')}"
        )
        emb.set_author(
            name=f"{mode} dispatch from Super Earth at wartime {gamevent.game_time}"
        )
        emb.set_footer(text=f"{custom_strftime(newsfeed.retrieved_at)}")
        return emb

    @staticmethod
    def EpisodeEmbed(gamevent: GameEvent, mode="started") -> discord.Embed:
        episode: Episode = gamevent.value
        dump = {}
        if mode == "Changed":
            episode, dump = gamevent.value

        title, desc = episode.to_str()
        emb = discord.Embed(
            title=f"{title}",
            description=desc,
            timestamp=episode.retrieved_at,
            color=0x222222,
        )

        emb.add_field(name="race", value=str(episode.race))

        emb.add_field(name="startWarTime", value=str(episode.start_war_time))

        emb.add_field(name="bannerImageId32", value=str(episode.banner_image_id32))

        emb.add_field(name="status", value=str(episode.status))
        if episode.end_war_time:
            emb.add_field(name="endWarTime", value=str(episode.end_war_time))

        emb.add_field(
            name="Phases",
            value=", ".join(f"{e}-{r.id32}" for e, r in enumerate(episode.phases)),
            inline=False,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(episode.retrieved_at, 'F')}"
        )
        emb.add_field(
            name="Rewards",
            value=", ".join(f"{r.mix_id}x{r.amount}" for r in episode.rewards),
            inline=False,
        )
        justnull = False
        for i, v in dump.items():
            new = v.get("new", {})
            old = v.get("old", {})
            if old is None or new is None:
                justnull = True
            else:
                justnull = False

            emb.add_field(
                name=f"Changed Field {i}",
                value=f"Old:{json.dumps(old, default=str)[:200]}\n\nNew:{json.dumps(new, default=str)[:200]}",
                inline=True,
            )
        emb.set_author(name=f"{mode} episode at wartime {gamevent.game_time}")
        emb.set_footer(text=f"{custom_strftime(episode.retrieved_at)}")
        return emb, justnull

    @staticmethod
    def EpisodePhaseEmbed(gamevent: GameEvent, mode="started") -> discord.Embed:
        episodephase: EpisodePhase = gamevent.value
        dump = {}
        if mode == "Changed":
            episodephase, dump = gamevent.value

        title, desc = episodephase.to_str()
        emb = discord.Embed(
            title=f"Episode {episodephase.episode_id32} Phase-{title}",
            description=desc,
            timestamp=episodephase.retrieved_at,
            color=0x222222,
        )

        emb.add_field(name="status", value=str(episodephase.status))

        emb.add_field(name="Intro Media Id32", value=str(episodephase.intro_media_id32))
        emb.add_field(name="Outro Media Id32", value=str(episodephase.outro_media_id32))

        for e, ent in enumerate(episodephase.entries):
            emb.add_field(name=f"Entry {e}", value=f"{str(ent)}"[:512], inline=False)

        emb.add_field(
            name="Rewards",
            value=", ".join(f"{r.mix_id}x{r.amount}" for r in episodephase.rewards),
            inline=False,
        )
        emb.add_field(
            name="Timestamp", value=f"Timestamp:{fdt(episodephase.retrieved_at, 'F')}"
        )
        justnull = False
        for i, v in dump.items():
            new = v.get("new", {})
            old = v.get("old", {})
            if old is None or new is None:
                justnull = True
            else:
                justnull = False
            emb.add_field(
                name=f"Changed Field {i}",
                value=f"Old:{json.dumps(old, default=str)[:200]}\n\nNew:{json.dumps(new, default=str)[:200]}",
                inline=True,
            )
        emb.set_author(name=f"{mode} phase at wartime {gamevent.game_time}")
        emb.set_footer(text=f"{custom_strftime(episodephase.retrieved_at)}")
        return emb, justnull


def update_retrieved_at(data, nowv):
    if isinstance(data, dict):
        for k, v in data.items():
            if k == "retrieved_at":
                data[k] = nowv
            else:
                update_retrieved_at(v, nowv)
    elif isinstance(data, list):
        for item in data:
            update_retrieved_at(item, nowv)


class HelldiversAutoLog(commands.Cog, TC_Cog_Mixin):
    def __init__(self, bot):
        self.bot: TCBot = bot
        self.loghook = []
        self.get_running = False
        self.event_log = []
        self.spot = 1
        self.batches: dict[int, Batch] = {}
        self.test_with = []
        self.titleids = {}
        self.messageids = {}
        self.dispatchesids = {}
        self.last_move = {}
        self.redirect_hook = ""
        snap = hd2.load_from_json("./saveData/mt_pairs.json")
        if snap:
            for i, v in snap["titles"].items():
                self.titleids[int(i)] = v
            for i, v in snap["messages"].items():
                self.messageids[int(i)] = v
            if isinstance(snap.get("dispatches"), dict):
                for i, v in snap["dispatches"].items():
                    self.dispatchesids[int(i)] = v
        self.lock = asyncio.Lock()
        self.load_test_files()
        nowd = datetime.datetime.now()
        st = datetime.datetime(
            nowd.year,
            nowd.month,
            nowd.day,
            nowd.hour,
            int(nowd.minute // 2) * 2,
        )
        # Rule for grabbing from api.
        robj2 = rrule(freq=MINUTELY, interval=1, dtstart=st)
        self.QueueAll: asyncio.Queue[List[GameEvent]] = asyncio.Queue()
        self.EventQueue = asyncio.Queue()
        self.PlanetQueue = asyncio.Queue()
        if not TCTaskManager.does_task_exist("UpdateLog"):
            self.tc_task2 = TCTask("UpdateLog", robj2, robj2.after(st))
            self.tc_task2.assign_wrapper(self.updatelog)
        self.process_game_events.start()

    def cog_unload(self):
        TCTaskManager.remove_task("UpdateLog")
        self.process_game_events.cancel()
        hold = {
            "titles": self.titleids,
            "messages": self.messageids,
            "dispatches": self.dispatchesids,
        }
        hd2.save_to_json(hold, "./saveData/mt_pairs.json")

    def load_test_files(self):
        now = datetime.datetime.now(tz=datetime.timezone.utc)

        if os.path.exists("./saveData/testwith"):
            for filename in os.listdir("./saveData/testwith"):
                filepath = os.path.join("./saveData/testwith", filename)
                if os.path.isfile(filepath):
                    with open(filepath, "r") as file:
                        file_contents = json.load(file)
                        now = now + datetime.timedelta(days=1)
                        update_retrieved_at(file_contents, now.isoformat())

                        add = DiveharderAll(**file_contents)

                        self.test_with.append(add)

    async def batch_events(self, events: List[GameEvent]):
        """Stitch multiple events together into one, then check for combos"""

        for event in events:
            batch_id = event["batch"]
            if batch_id not in self.batches:
                self.batches[batch_id] = Batch(batch_id)
            self.batches[batch_id].process_event(event, self.apistatus)

        for batch_id in list(self.batches.keys()):
            texts = await self.batches[batch_id].combo_checker(self.apistatus)
            for t in texts:
                for hook in list(self.loghook):
                    with open("./saveData/extra_log.log", "a+") as log_file:
                        log_file.write(t[:1950] + "\n---------\n")
                    try:
                        await web.postMessageAsWebhookWithURL(
                            hook,
                            message_content=t[:1950],
                            display_username="SUPER EVENT",
                            avatar_url=self.bot.user.avatar.url,
                        )
                    except Exception as e:
                        await self.bot.send_error(e, "Webhook error")
                        if hook != AssetLookup.get_asset("loghook", "urls"):
                            self.loghook.remove(hook)
                            # ServerHDProfile.set_all_matching_webhook_to_none(hook)

            self.batches.pop(batch_id)

        return self.batches

    async def batch_events_2(self, events):
        async with self.lock:
            try:
                await self.batch_events(events)
            except Exception as ex:
                await self.bot.send_error(ex, "LOG ERROR", True)

    @tasks.loop(seconds=2)
    async def process_game_events(self):
        try:
            try:
                item = self.QueueAll.get_nowait()
                await self.send_event_list(item)
                await asyncio.sleep(0.02)
            except asyncio.QueueEmpty:
                pass
        except Exception as ex:
            await self.bot.send_error(ex, "LOG ERROR FOR POST", True)

    async def send_event_list(self, item_list: List[GameEvent]):
        embeds: List[discord.Embed] = []
        subthread: List[discord.Embed] = []

        for item in item_list:
            # Go through each game event, build embeds.
            if item.mode == EventModes.CHANGE:
                print("thing")
                ver, dum = item.value
                if ver.model_extra:
                    eembed = Embeds.dump_extras(ver, "Changed", item, dum)
                    embeds.append(eembed)
            else:
                values = item.value if isinstance(item.value, list) else [item.value]

                for value in values:
                    if isinstance(value, BaseModel) and value.model_extra:
                        eembed = Embeds.dump_extras(value, item.mode, item)
                        embeds.append(eembed)

            embed = await self.build_embed(item)
            if embed:
                if embed.title == "ResourceChange":
                    subthread.append(embed)
                else:
                    embeds.append(embed)
                    if embed.color == 0xAC50FE:
                        subthread.append(embed)

        # Position's switch
        thishook = AssetLookup.get_asset("subhook", "urls")
        if thishook:
            # Redirection code.
            for s in subthread:
                try:
                    await web.postMessageAsWebhookWithURL(
                        thishook,
                        message_content="This is a redirect",
                        display_username="Super Earth Event Log",
                        avatar_url=self.bot.user.avatar.url,
                        embed=[s],
                    )
                except Exception as e:
                    await self.bot.send_error(e, "Webhook error")

        if not embeds:
            return

        val_embed_groups = self.group_embeds(embeds)
        await self.send_embeds_through_webhook(val_embed_groups)

    def group_embeds(self, embeds: List[discord.Embed]):
        """Group Embeds Together."""
        val_embed_groups = []
        group = []
        for e in embeds:
            val = json.dumps(e.to_dict())
            size = len(val)
            if (
                sum(len(json.dumps(b.to_dict())) for b in group) + size > 6000
                or len(group) >= 10
            ):
                val_embed_groups.append(group)
                group = [e]
            else:
                group.append(e)
        if group:
            val_embed_groups.append(group)
        return val_embed_groups

    async def send_embeds_through_webhook(self, batches: List[discord.Embed]):
        for embeds in batches:
            with open("./saveData/embed_log.log", "a+") as log_file:
                for e in embeds:
                    log_file.write(json.dumps(e.to_dict()) + "\n---------\n")
            for hook in list(self.loghook):
                print(hook, self.loghook)
                try:
                    await web.postMessageAsWebhookWithURL(
                        hook,
                        message_content="",
                        display_username="Super Earth Event Log",
                        avatar_url=self.bot.user.avatar.url,
                        embed=embeds,
                    )
                except Exception as e:
                    await self.bot.send_error(e, "Webhook error")
                    if hook != AssetLookup.get_asset("loghook", "urls"):
                        self.loghook.remove(hook)

    async def send_last_planet_positions(self):
        now = discord.utils.utcnow()
        embs = []
        for ind, lis in self.last_move.items():
            embs.append(Embeds.dumpEmbedPlanet(lis[1], lis[2], lis[0], "changed"))
        if not embs:
            return
        batches = self.group_embeds(embs)
        await self.send_embeds_through_webhook(batches)

    async def build_embed(self, item: GameEvent) -> Optional[discord.Embed]:
        """Build up an embed.

        Args:
            item (GameEvent): _description_

        Returns:
           formatted discord embed.
        """
        event_type = item.mode
        if event_type == EventModes.GROUP:
            # Schedule a grouping task.
            task = asyncio.create_task(self.batch_events_2(item["value"]))
            return None

        batch = item["batch"]
        place = item["place"]
        value = item["value"]
        embed = None

        if item["cluster"]:
            if place == "planetAttacks":
                embed = Embeds.planetAttacksEmbed(
                    item, self.apistatus.planets, item.mode
                )
                embed.set_author(
                    name=f"{embed._author['name']} at wt {item['game_time']}"
                )

                return embed
        if event_type == EventModes.DEADZONE:
            embed = Embeds.deadzoneWarningEmbed(value, "started")
        if event_type == EventModes.TIME_TRAVEL:
            embed = Embeds.timetravelWarningEmbed(value, "started", item)
        if event_type == EventModes.DEADZONE_END:
            embed = Embeds.deadzoneWarningEmbed(
                value,
                "ended",
            )
        if event_type == EventModes.NEW:
            if place == "campaign":
                embed = Embeds.campaignLogEmbed(
                    value,
                    self.apistatus.planets.get(int(value.planetIndex), None),
                    "started",
                )
            elif place == "planetAttacks":
                embed = Embeds.planetAttackEmbed(
                    value, self.apistatus.planets, "started"
                )
            elif place == "planetevents":
                embed = Embeds.planeteventsEmbed(
                    value,
                    self.apistatus.planets.get(int(value.planetIndex), None),
                    "started",
                )
            elif place == "planetEffects":
                embed = Embeds.planeteffectsEmbed(
                    value,
                    self.apistatus.planets.get(int(value.index), None),
                    build_planet_effect(
                        self.apistatus.statics.effectstatic, value.galacticEffectId
                    ),
                    value.place_id,
                    "added",
                )
            elif place == "resources":
                embed = Embeds.resourceEmbed(
                    value,
                    "added",
                )
            elif place == "globalEvents":
                ti = value.titleId32
                mi = value.messageId32
                tc, mc = False, False
                if value.title and ti is not None:
                    if self.titleids.get(ti, None) != value.title:
                        self.titleids[ti] = value.title
                        tc = True
                if value.message and mi is not None:
                    if self.messageids.get(mi, None) != value.message:
                        self.messageids[mi] = value.message
                        mc = True
                aid = value.assignmentId32
                tag = ""
                if aid:
                    tag = self.apistatus.all_cache.mo_cache.get_tag(
                        aid, value.retrieved_at
                    )
                embed = Embeds.globalEventEmbed(
                    value, "started", moid=tag, currstat=self.apistatus
                )
            elif place == "news":
                targetid = item.value.published * item.value.id
                if item.value.message:
                    stored = self.dispatchesids.get(targetid, "")
                    if stored != item.value.message:
                        self.dispatchesids[targetid] = item.value.message
                embed = Embeds.NewsFeedEmbed(item.value, item, "New")
            elif place == "episode":
                embed, _ = Embeds.EpisodeEmbed(item, "New")
            elif place == "episodephase":
                embed, _ = Embeds.EpisodePhaseEmbed(item, "New")
            elif place == "planetregions":
                planet = self.apistatus.planets.get(int(value.planetIndex), None)
                embed = Embeds.RegionEmbed_PlanetRegion(
                    value, planet, f"added in {place}"
                )
            elif place == "regioninfo":
                planet = self.apistatus.planets.get(int(value.planetIndex), None)
                embed = Embeds.RegionEmbed_PlanetRegionInfo(
                    value, planet, f"added in {place}"
                )
            elif place == "TimeMarchesOn":
                pass
                embed = Embeds.timeEmbed(value, "UNIX Day", mode=f"added")
            elif place == "TimeMarchesOn_2":
                embed = Embeds.timeEmbed(value, "Wartime Day", mode=f"added")
            else:
                embed = Embeds.dumpEmbedNew(value, place, mode=f"added")

        elif event_type == EventModes.REMOVE:
            if place == "campaign":
                embed = Embeds.campaignLogEmbed(
                    value,
                    self.apistatus.planets.get(int(value.planetIndex), None),
                    "ended",
                )
            elif place == "planetAttacks":
                embed = Embeds.planetAttackEmbed(value, self.apistatus.planets, "ended")
            elif place == "planetevents":
                embed = Embeds.planeteventsEmbed(
                    value,
                    self.apistatus.planets.get(int(value.planetIndex), None),
                    "ended",
                )
            elif place == "planetEffects":
                embed = Embeds.planeteffectsEmbed(
                    value,
                    self.apistatus.planets.get(int(value.index), None),
                    build_planet_effect(
                        self.apistatus.statics.effectstatic, value.galacticEffectId
                    ),
                    value.place_id,
                    "removed",
                )
            elif place == "globalEvents":
                ti = value.titleId32
                mi = value.messageId32
                tc, mc = False, False
                if value.title and ti is not None:
                    if self.titleids.get(ti, None) != value.title:
                        self.titleids[ti] = value.title
                        tc = True
                if value.message and mi is not None:
                    if self.messageids.get(mi, None) != value.message:
                        self.messageids[mi] = value.message
                        mc = True
                aid = value.assignmentId32
                tag = ""
                if aid:
                    tag = self.apistatus.all_cache.mo_cache.get_tag(
                        aid, value.retrieved_at
                    )
                embed = Embeds.globalEventEmbed(
                    value, "ended", moid=tag, currstat=self.apistatus
                )
            elif place == "news":
                embed = Embeds.NewsFeedEmbed(item.value, item, "Retired")
            elif place == "episode":
                embed, _ = Embeds.EpisodeEmbed(item, "Retired")
            elif place == "episodephase":
                embed, _ = Embeds.EpisodePhaseEmbed(item, "Retired")
            elif place == "resources":
                embed = Embeds.resourceEmbed(
                    value,
                    "removed",
                )
            elif place == "planetregions":
                planet = self.apistatus.planets.get(int(value.planetIndex), None)
                embed = Embeds.RegionEmbed_PlanetRegion(
                    value, planet, f"removed in {place}"
                )
            elif place == "regioninfo":
                planet = self.apistatus.planets.get(int(value.planetIndex), None)
                embed = Embeds.RegionEmbed_PlanetRegionInfo(
                    value, planet, f"removed in {place}"
                )
            else:
                embed = Embeds.dumpEmbedNew(value, place, mode=f"removed")
        elif event_type == EventModes.CHANGE:
            print("IS_EventModes.CHANGE")
            info, dump = value
            if place == "planets" or place == "planetInfo":
                planet = self.apistatus.planets.get(int(info.index), None)
                if planet:
                    # planets- owner, regenRate
                    # Every 15 minutes
                    if "maxHealth" in dump and len(list(dump.keys())) == 1:
                        if info.index in [258, 259]:
                            name, sector = planet.get_name(False), planet.sector
                            color = colors2.get(planet.currentOwner.lower(), 0x8C90B0)
                            embed = discord.Embed(
                                title=f"{name} max hp changed to `{dump['maxHealth']['new']}`"
                            )
                            return embed
                        else:
                            embed = Embeds.dumpEmbedPlanet(
                                info, dump, planet, f"changed in {place}"
                            )

                    elif "position" in dump and len(list(dump.keys())) == 1:
                        if int(info.index) not in self.last_move:
                            self.last_move[int(info.index)] = [planet, info, dump]
                            return Embeds.dumpEmbedPlanet(
                                info, dump, planet, f"changed in {place}"
                            )
                        elif (
                            info.retrieved_at
                            - self.last_move[int(info.index)][1].retrieved_at
                        ).total_seconds() > 3600:
                            self.last_move[int(info.index)] = [planet, info, dump]
                            return Embeds.dumpEmbedPlanet(
                                info, dump, planet, f"changed in {place}"
                            )
                        self.last_move[int(info.index)] = [planet, info, dump]
                        if info.retrieved_at.minute % 15 != 0:
                            return None
                        embed = Embeds.dumpEmbedPlanet(
                            info, dump, planet, f"changed in {place}"
                        )
                        if (
                            info.retrieved_at.hour % 2 == 0
                            or info.retrieved_at.minute != 0
                        ):
                            embed.title = "ResourceChange"
                    else:
                        embed = Embeds.dumpEmbedPlanet(
                            info, dump, planet, f"changed in {place}"
                        )
                else:
                    embed = Embeds.dumpEmbed(
                        info, dump, "planet", f"changed in {place}"
                    )

            if place == "regions":
                planet = self.apistatus.planets.get(int(info.planetIndex), None)
                if planet:
                    embed = Embeds.dumpEmbedRegion(
                        info, dump, planet, f"changed in {place}"
                    )
                else:
                    embed = Embeds.dumpEmbedRegion(
                        info, dump, planet, f"changed in {place}"
                    )
            elif place == "episode":
                embed, justnull = Embeds.EpisodeEmbed(item, "Changed")
                if justnull:
                    embed = None
            elif place == "episodephase":
                embed, justnull = Embeds.EpisodePhaseEmbed(item, "Changed")
                if justnull:
                    embed = None
            elif place == "stats_raw":
                embed = Embeds.dumpEmbed(info, dump, "stats", "changed")
            elif place == "info_raw":
                embed = Embeds.dumpEmbed(info, dump, "info", "changed")
            elif place == "station":
                if "currentElectionEndWarTime" in dump and len(dump) == 1:
                    return None
                embed = Embeds.spaceStationEmbed(info, dump, self.apistatus, "changed")
            elif place == "globalEvents":
                listv = [k for k in dump.keys()]
                ti = info.titleId32
                mi = info.messageId32
                tc, mc = False, 0
                aid = info.assignmentId32
                tag = ""
                if aid:
                    tag = self.apistatus.all_cache.mo_cache.get_tag(
                        aid, info.retrieved_at
                    )
                footer_delta = ""
                if info.title:
                    stored = hdml_parse(self.titleids.get(ti, ""))
                    new = hdml_parse(info.title)
                    if stored != new:
                        self.titleids[ti] = info.title
                        tc = True
                if info.message:
                    stored = hdml_parse(self.messageids.get(mi, ""))
                    new = hdml_parse(info.message)
                    if stored != new:
                        diff = difflib.ndiff(stored.splitlines(), new.splitlines())
                        delta = list(diff)
                        # print(delta)
                        self.bot.logs.error("global event change %s", str(delta))
                        self.messageids[mi] = info.message
                        mc = len(delta) + 1
                if all(key in ["title", "message"] for key in listv):
                    if tc or mc > 0:
                        embed = Embeds.globalEventEmbed(
                            info,
                            f"changed_{tc},{mc}",
                            ",".join(listv),
                            moid=tag,
                            currstat=self.apistatus,
                        )
                else:
                    embed = Embeds.globalEventEmbed(
                        info,
                        "changed",
                        ",".join(listv),
                        moid=tag,
                        currstat=self.apistatus,
                    )
            elif place == "news":
                targetid = info.published * info.id
                edit = False
                if info.message:
                    stored = self.dispatchesids.get(targetid, "")
                    if stored != info.message:
                        self.dispatchesids[targetid] = info.message
                        edit = True
                if edit:
                    embed = Embeds.NewsFeedEmbed(info, item, "Changed")
            elif place == "resources":
                if "currentValue" in dump and len(list(dump.keys())) == 1:
                    if info.retrieved_at.minute % 15 != 0:
                        return None
                    embed = Embeds.resourceEmbed(info, item, "changed", "")
                    embed.title = "ResourceChange"
                    embed.set_author(
                        name=f"{embed._author['name']} at wt {item['game_time']}"
                    )
                    return embed
                embed = Embeds.resourceEmbed(info, "changed", "")
        if embed:
            embed.set_author(name=f"{embed._author['name']} at wt {item['game_time']}")
        return embed

    @process_game_events.error
    async def logerror(self, ex):
        await self.bot.send_error(ex, "LOG ERROR FOR POST", True)

    async def updatelog(self):
        """TC_TASK, Runs every minute on the dot."""
        try:
            if not self.get_running:
                task = asyncio.create_task(self.load_log())
            else:
                self.bot.logs.warning("LOG UPDATE WARNING: CANNOT SCHEDULE CALL!")

        except Exception as e:
            self.get_running = False
            await self.bot.send_error(e, "LOG ERROR", True)
            self.get_running = False

    async def load_log(self):
        """Ran within update_log"""
        try:
            await asyncio.wait_for(self.main_log(), timeout=60)
        except Exception as e:
            self.get_running = False
            await self.bot.send_error(e, "LOG ERROR OUTER", True)
            self.get_running = False

    async def main_log(self):
        """
        Load results from api.
        """

        # 1: GET WEBHOOKS.
        if not self.loghook:
            hooks = ServerHDProfile.get_entries_with_webhook()
            lg = [AssetLookup.get_asset("loghook", "urls")]
            for h in hooks:
                lg.append(h)
            self.redirect_hook = AssetLookup.get_asset("subhook", "urls")
            self.loghook = lg

        self.get_running = True
        if self.test_with:
            # Code for testing the auto log.
            if self.spot >= len(self.test_with):
                return
            lastwar = self.test_with[self.spot - 1]
            now = self.test_with[self.spot]
            events, warstat = await self.apistatus.get_now(lastwar, self.QueueAll, now)

            self.spot += 1
            if events:
                item = GameEvent(
                    mode=EventModes.GROUP,
                    place="GROUP",
                    batch=501,
                    value=events,
                )
                await self.QueueAll.put([item])

            self.apistatus.warall = warstat
        else:
            events, warstat = await self.apistatus.get_now(
                self.apistatus.warall, self.QueueAll, None, None
            )
            if events:
                item = GameEvent(
                    mode=EventModes.GROUP,
                    place="GROUP",
                    batch=501,
                    value=events,
                )
                await self.QueueAll.put([item])
        self.get_running = False

    @commands.is_owner()
    @commands.command(name="now_test")
    async def load_test_now(self, ctx: commands.Context):
        await self.load_log()
        await ctx.send("Done testing now.")

    @commands.is_owner()
    @commands.command(name="wartime")
    async def TimeMarchesOn(self, ctx: commands.Context):
        wartime = self.apistatus.warall.status
        embed = Embeds.timeEmbed(wartime, "started", mode=f"added")
        await ctx.send(embed=embed)

    @commands.is_owner()
    @commands.command(name="planeteffectcache")
    async def GetPlanetCache(self, ctx: commands.Context):
        cache = self.apistatus.last_effect_cache

        json_data = json.dumps(
            cache,
            indent=4,
            ensure_ascii=False,
            default=str,
        )

        file = discord.File(
            io.BytesIO(json_data.encode("utf-8")),
            filename="planet_effect_cache.json",
        )

        await ctx.send(
            content="Planet effect cache:",
            file=file,
        )

    @commands.is_owner()
    @commands.command(name="searchlog")
    async def LogSearch(
        self,
        ctx: commands.Context,
        start_url: str,
        end_url: str,
    ):
        start_message = await urltomessage(
            link=start_url,
            bot=self.bot,
        )
        end_message = await urltomessage(
            link=end_url,
            bot=self.bot,
        )

        data_path: str = "./hd2json/planets/planets.json"

        with open(data_path, "r") as file:
            planets_data_json = json.load(file)

        webhook_servers = {}
        if not self.loghook:
            hooks = ServerHDProfile.get_entries_with_webhook()
            lg = [AssetLookup.get_asset("loghook", "urls")]
            for h in hooks:
                lg.append(h)
            self.redirect_hook = AssetLookup.get_asset("subhook", "urls")
            self.loghook = lg

        gui.gprint(self.loghook)
        for webhook in self.loghook:
            webhook_url = webhook

            if not webhook_url:
                continue

            try:
                webhook_id = int(webhook_url.split("/")[-2])
            except (ValueError, IndexError):
                continue

            webhook = discord.Webhook.from_url(
                webhook_url,
                client=self.bot,
            )
            webhook_servers[webhook_id] = {
                "webhook": webhook,
            }
        if start_message is None or end_message is None:
            await ctx.send("Could not resolve one or both message URLs.")
            return

        if start_message.channel.id != end_message.channel.id:
            await ctx.send("Both messages must be in the same channel.")
            return

        channel = start_message.channel

        start_id = start_message.id
        end_id = end_message.id

        if start_id > end_id:
            start_id, end_id = end_id, start_id

        last_effect_cache = {}
        matches = []

        catch = 0

        def get_from_json(index):
            pval = planets_data_json.get(str(index), None)
            name = sector = "NA"
            if pval:
                name = pval["name"]
                sector = pval["sector"]
            return name, sector

        async for message in channel.history(
            limit=None,
            after=discord.Object(id=start_id - 1),
            before=discord.Object(id=end_id + 1),
            oldest_first=True,
        ):
            entry = webhook_servers.get(message.webhook_id)
            if not entry:
                continue

            webhook = entry["webhook"]

            # Copy every embed so we can modify only the matching ones.
            updated_embeds = [
                discord.Embed.from_dict(embed.to_dict()) for embed in message.embeds
            ]
            modified = False

            for embed_index, embed in enumerate(message.embeds):
                mode = "none"
                footer = embed.footer.text
                date = footer.split(",")[-1].strip()
                text = "\n".join(
                    [
                        embed.title or "",
                        embed.description or "",
                        *[f"{field.name}: {field.value}" for field in embed.fields],
                    ]
                )
                if "Event Details" in text:
                    if "Global Event started" in text:
                        mode = "deploys to"
                    if "Global Event ended" in text:
                        mode = "leaves"

                for field in embed.fields:
                    if field.name.lower() != "event details":
                        continue

                    catch += 1

                    effect_match = re.search(
                        r"effectIds:`(\[[^\]]*\])`",
                        field.value,
                    )
                    planet_match = re.search(
                        r"planetIndices:`(\[[^\]]*\])`",
                        field.value,
                    )

                    if not (effect_match or planet_match):
                        continue

                    effect_ids = list(
                        map(int, re.findall(r"\d+", effect_match.group(1)))
                    )
                    planet_indices = list(
                        map(int, re.findall(r"\d+", planet_match.group(1)))
                    )

                    currstat = self.apistatus
                    if not currstat:
                        continue

                    effect_names = []
                    for effect_id in effect_ids:
                        effect = build_planet_effect(
                            currstat.statics.effectstatic, effect_id
                        )
                        if effect:
                            effect_names.append((effect_id, effect.name))

                    planet_names = []
                    planet_json_names = []
                    for planet_index in planet_indices:
                        planet = currstat.planets.get(planet_index)
                        if planet:
                            planet_names.append(planet.get_name(False))
                            pn, sn = get_from_json(planet_index)
                            planet_json_names.append((planet_index, pn, sn))
                    if not effect_names and not planet_names:
                        continue

                    # Modify only the embed containing Event Details.
                    target_embed = updated_embeds[embed_index]

                    # Avoid duplicating fields if the command is run again.
                    existing_fields = {f.name for f in target_embed.fields}

                    if effect_names and "Effects" not in existing_fields:
                        target_embed.add_field(
                            name="Effects",
                            value="\n".join(n for _, n in effect_names)[:1024],
                            inline=False,
                        )

                    if planet_names and "Planets" not in existing_fields:
                        target_embed.add_field(
                            name="Planets",
                            value="\n".join(planet_names)[:1024],
                            inline=False,
                        )
                    for eid, en in effect_names:
                        if "Enemies" in en:
                            for pid, pn, s in planet_json_names:
                                matches.append((eid, en, mode, pid, pn, date))

                    modified = True

            if modified:
                try:
                    await webhook.edit_message(
                        message.id,
                        embeds=updated_embeds,
                    )
                    gui.gprint(f"Updated embeds in {message.jump_url}")

                except discord.HTTPException as exc:
                    gui.gprint(f"Failed to edit {message.jump_url}: {exc}")

        def parse_date(value):
            value = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", value)
            return datetime.datetime.strptime(value, "%I:%M%p UTC %d %b %Y")

        # Sort oldest to newest
        matches.sort(key=lambda item: parse_date(item[-1]))
        for m in matches:
            eid, en, mode, pid, pn, date = m
            add = True
            if "leaves" in mode:
                add = False
            uvar = get_geffect_place_id(
                last_effect_cache, str(eid), str(pid), add=add, counter_default=172
            )
            newtext = f"Assault Division: {en} {uvar} {mode} {pn} ({date})"
            await ctx.send(newtext)

    @commands.is_owner()
    @commands.command(name="searchlog_planeteffect")
    async def LogSearchEvt(
        self,
        ctx: commands.Context,
        start_url: str,
        end_url: str,
    ):
        start_message = await urltomessage(
            link=start_url,
            bot=self.bot,
        )
        end_message = await urltomessage(
            link=end_url,
            bot=self.bot,
        )

        data_path: str = "./hd2json/planets/planets.json"

        with open(data_path, "r") as file:
            planets_data_json = json.load(file)

        webhook_servers = {}
        if not self.loghook:
            hooks = ServerHDProfile.get_entries_with_webhook()
            lg = [AssetLookup.get_asset("loghook", "urls")]
            for h in hooks:
                lg.append(h)
            self.redirect_hook = AssetLookup.get_asset("subhook", "urls")
            self.loghook = lg

        gui.gprint(self.loghook)
        for webhook in self.loghook:
            webhook_url = webhook

            if not webhook_url:
                continue

            try:
                webhook_id = int(webhook_url.split("/")[-2])
            except (ValueError, IndexError):
                continue

            webhook = discord.Webhook.from_url(
                webhook_url,
                client=self.bot,
            )
            webhook_servers[webhook_id] = {
                "webhook": webhook,
            }
        if start_message is None or end_message is None:
            await ctx.send("Could not resolve one or both message URLs.")
            return

        if start_message.channel.id != end_message.channel.id:
            await ctx.send("Both messages must be in the same channel.")
            return

        channel = start_message.channel

        start_id = start_message.id
        end_id = end_message.id

        if start_id > end_id:
            start_id, end_id = end_id, start_id

        last_effect_cache = {}
        matches = []

        catch = 0

        def get_from_json(index):
            pval = planets_data_json.get(str(index), None)
            name = sector = "NA"
            if pval:
                name = pval["name"]
                sector = pval["sector"]
            return name, sector

        async for message in channel.history(
            limit=None,
            after=discord.Object(id=start_id - 1),
            before=discord.Object(id=end_id + 1),
            oldest_first=True,
        ):
            entry = webhook_servers.get(message.webhook_id)
            if not entry:
                continue

            webhook = entry["webhook"]

            # Copy every embed so we can modify only the matching ones.
            updated_embeds = [
                discord.Embed.from_dict(embed.to_dict()) for embed in message.embeds
            ]
            modified = False

            for embed_index, embed in enumerate(message.embeds):
                mode = "none"
                footer = embed.footer.text
                date = footer.split(",")[-1].strip()
                text = "\n".join(
                    [
                        embed.title or "",
                        embed.description or "",
                        *[f"{field.name}: {field.value}" for field in embed.fields],
                    ]
                )
                if "is unknown" not in text:
                    continue
                if "Effect" in text:
                    if "Effect added" in text:
                        mode = "deploys to"
                    if "Effect removed" in text:
                        mode = "leaves"

                effect_id = None
                place_id = None
                planet_id = None

                for field in embed.fields:
                    field_name = field.name.strip().casefold()
                    field_value = field.value.strip().strip("`").strip()

                    if field_name == "galactic effect id":
                        if re.fullmatch(r"\d+", field_value):
                            effect_id = int(field_value)

                    elif field_name == "place id":
                        place_id = field_value

                # Extract planet ID from Planet P#170:
                planet_match = re.search(
                    r"\bPlanet\s+P#(\d+)\s*:",
                    text,
                    flags=re.IGNORECASE,
                )

                if planet_match:
                    planet_id = int(planet_match.group(1))

                gui.gprint(effect_id, place_id, planet_id)
                if effect_id is None or place_id is None or planet_id is None:
                    continue

                catch += 1

                currstat = self.apistatus
                if not currstat:
                    gui.gprint("NO STAT")
                    continue

                effect = build_planet_effect(
                    currstat.statics.effectstatic, int(effect_id)
                )
                gui.gprint(currstat.statics.effectstatic)

                planet = currstat.planets.get(planet_id)

                gui.gprint(effect_id, effect)
                if not effect and not planet:
                    continue

                effect_names = [(effect_id, effect.name)] if effect else []

                gui.gprint(effect_names)
                planet_names = []
                planet_json_names = []

                if planet:
                    planet_names.append(planet.get_name(False))

                    pn, sn = get_from_json(planet_id)
                    planet_json_names.append((planet_id, pn, sn))

                # Modify only the embed containing the matching event.
                target_embed = updated_embeds[embed_index]

                existing_fields = {f.name for f in target_embed.fields}
                await ctx.send(
                    f"Processing embed for place {message.jump_url}: Found {effect_names[0][1]} "
                )
                if effect_names and effect_names[0][1] not in existing_fields:
                    target_embed.add_field(
                        name=effect_names[0][1],
                        value="\n".join(n for _, n in effect_names)[:1024],
                        inline=False,
                    )

                    gui.gprint(f"Updated embeds in {message.jump_url}")

                if planet_names and "Planets" not in existing_fields:
                    target_embed.add_field(
                        name="Planets",
                        value="\n".join(planet_names)[:1024],
                        inline=False,
                    )

                if effect and planet:
                    if "is unknown" not in effect.description:
                        matches.append(
                            (
                                effect_id,
                                effect,
                                mode,
                                planet_id,
                                pn,
                                place_id,
                                date,
                            )
                        )

                modified = True

            if modified:
                try:
                    await webhook.edit_message(
                        message.id,
                        embeds=updated_embeds,
                    )
                    gui.gprint(f"Updated embeds in {message.jump_url}")

                except discord.HTTPException as exc:
                    gui.gprint(f"Failed to edit {message.jump_url}: {exc}")

        def parse_date(value):
            value = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", value)
            return datetime.datetime.strptime(value, "%I:%M%p UTC %d %b %Y")

        # Sort oldest to newest
        matches.sort(key=lambda item: parse_date(item[-1]))
        for m in matches:
            eid, effect, mode, pid, pn, place_id, date = m

            add = "leaves" not in mode

            # uvar = get_geffect_place_id(
            #     last_effect_cache,
            #     str(eid),
            #     str(pid),
            #     add=add,
            #     counter_default=172,
            # )
            if "Enemies" in effect.name:
                newtext = (
                    f"Assault Division: {effect.name} {place_id} {mode} {pn} ({date}) "
                )
            else:
                if mode == "deploys to":
                    newtext = f"{pn} is established as a {effect.name} POI ({date}) "
                else:
                    newtext = (
                        f"{pn} is no longer marked as a {effect.name} POI ({date}) "
                    )

            await ctx.send(newtext)

    @commands.is_owner()
    @commands.command(name="export_howl")
    async def export_howl(
        self,
        ctx: commands.Context,
        start_url: str,
        include_embeds: bool = True,
    ):
        """Export every message AFTER start_url as JSON for howl_compose.py.
        The start message must be in an autolog channel of its own server.
        Usage: !export_howl <message url> [include_embeds]"""

        SAVE_PATH = "./saveData/howl_export.json"
        MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # Discord's default attachment limit
        ONLY_AUTOLOG_POSTS = True  # skip anything not posted by the autolog webhooks

        start_message = await urltomessage(link=start_url, bot=self.bot)
        if start_message is None:
            await ctx.send("Could not resolve that message URL.")
            return

        channel = start_message.channel
        guild = getattr(channel, "guild", None)
        if guild is None:
            await ctx.send("That message is not in a server channel.")
            return

        # Which channels in the START MESSAGE'S server are autolog channels?
        hook_urls = [AssetLookup.get_asset("loghook", "urls")]
        hook_urls += ServerHDProfile.get_entries_with_webhook()

        autolog_channels: Dict[int, set] = {}  # channel_id -> {webhook_id, ...}
        for url in hook_urls:
            if not url:
                continue
            try:
                # fetch() asks Discord which guild/channel this webhook posts into.
                hook = await discord.Webhook.from_url(url, client=self.bot).fetch()
            except (discord.HTTPException, ValueError) as exc:
                gui.gprint(f"Skipping autolog webhook that could not be fetched: {exc}")
                continue
            if hook.guild_id == guild.id and hook.channel_id:
                autolog_channels.setdefault(hook.channel_id, set()).add(hook.id)

        if channel.id not in autolog_channels:
            if autolog_channels:
                listed = ", ".join(f"<#{cid}>" for cid in autolog_channels)
                await ctx.send(
                    f"{channel.mention} is not an autolog channel for **{guild.name}**. "
                    f"Its autolog channel(s): {listed}"
                )
            else:
                await ctx.send(f"**{guild.name}** has no autolog channel set up.")
            return

        autolog_hook_ids = autolog_channels[channel.id]

        status = await ctx.send(
            f"Scanning {channel.mention} ({guild.name}) after {start_message.jump_url} ..."
        )

        exported: List[Dict[str, Any]] = []
        async for message in channel.history(
            limit=None,
            after=start_message,  # exclusive: the start message itself is skipped
            oldest_first=True,
        ):
            if ONLY_AUTOLOG_POSTS and message.webhook_id not in autolog_hook_ids:
                continue
            if not message.content and not message.embeds:
                continue

            exported.append(
                {
                    "id": str(message.id),
                    # howl_compose reads "timestamp" (ISO 8601, UTC) as the event time
                    # unless the line carries its own "(10:20am UTC 12th Aug 2026)" stamp.
                    "timestamp": message.created_at.astimezone(
                        datetime.timezone.utc
                    ).isoformat(),
                    "author": message.author.display_name,
                    "webhook_id": str(message.webhook_id)
                    if message.webhook_id
                    else None,
                    "jump_url": message.jump_url,
                    "content": message.content or "",
                    # embed.to_dict() gives title / description / fields[name,value],
                    # which is exactly what howl_compose.message_lines() walks.
                    "embeds": [e.to_dict() for e in message.embeds]
                    if include_embeds
                    else [],
                }
            )

            if len(exported) % 500 == 0:
                await status.edit(
                    content=f"Scanning {channel.mention} ... {len(exported)} messages so far"
                )

        if not exported:
            await status.edit(content="No autolog messages found after that one.")
            return

        json_data = json.dumps(
            {"messages": exported}, indent=2, ensure_ascii=False, default=str
        )

        os.makedirs(os.path.dirname(SAVE_PATH), exist_ok=True)
        with open(SAVE_PATH, "w", encoding="utf-8") as fh:
            fh.write(json_data)

        first = exported[0]["timestamp"]
        last = exported[-1]["timestamp"]
        summary = f"Exported {len(exported)} messages ({first} → {last}). Saved to `{SAVE_PATH}`."

        payload = json_data.encode("utf-8")
        if len(payload) <= MAX_UPLOAD_BYTES:
            await status.edit(content=summary)
            await ctx.send(
                file=discord.File(io.BytesIO(payload), filename="howl_export.json")
            )
        else:
            await status.edit(
                content=summary + " Too large to upload; grab it from disk."
            )

    @commands.is_owner()
    @commands.command(name="get_last_recorded_positions")
    async def get_last_recorded_positions(self, ctx: commands.Context):
        await self.send_last_planet_positions()
        await ctx.send("Last Planet Positions sent through Auto Log Embeds.")

    @commands.is_owner()
    @commands.command(name="planeteffectget")
    async def peffect(self, ctx: commands.Context):
        await process_planet_attacks(
            self.apistatus.warall.status.planetActiveEffects,
            [],
            "planetEffects",
            ["index", "galacticEffectId"],
            self.QueueAll,
            1234567890,
        )
        await ctx.send("Done testing now.")

    @property
    def apistatus(self) -> hd2.ApiStatus:
        return self.bot.get_cog("HelldiversCog").apistatus


async def setup(bot):
    module_name = "cogs.HD2AutoLog"

    await bot.add_cog(HelldiversAutoLog(bot))


async def teardown(bot):
    await bot.remove_cog("HelldiversAutoLog")
