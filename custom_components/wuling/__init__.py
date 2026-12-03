import asyncio
import logging
import aiohttp
import voluptuous as vol
from datetime import timedelta
import hashlib
import time
import json
import random
import string

from .converters.base import NumberSensorConv, get_value
from homeassistant.core import HomeAssistant, State, ServiceCall, SupportsResponse, callback
from homeassistant.const import (
    Platform,
    CONF_ACCESS_TOKEN,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    PERCENTAGE,
    UnitOfLength,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfElectricPotential,
    UnitOfElectricCurrent,
    UnitOfTime,
    UnitOfPower,
    UnitOfSpeed,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, CoordinatorEntity
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.exceptions import IntegrationError
from homeassistant.helpers.entity import EntityCategory

from .converters.base import *


DOMAIN = 'wuling'
TITLE = '五菱汽车'
API_BASE = 'https://openapi.baojun.net/junApi/sgmw'
SLOW_UPDATE_INTERVAL = 600  # 检车/胎压这类慢数据的拉取间隔（秒）

SUPPORTED_PLATFORMS = [
    Platform.BUTTON,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.LOCK,
    Platform.CLIMATE,
    Platform.DEVICE_TRACKER,
]
_LOGGER = logging.getLogger(__name__)


def generate_random_letters(length):
    letters = string.ascii_letters
    return ''.join(random.choice(letters) for _ in range(length))

sgmwnonce = generate_random_letters(10)
sgmwappcode = 'sgmw_llb'
sgmwappversion = '1691'
sgmwsystem = 'android'
sgmwsystemversion = '10'


class NonZeroNumberSensorConv(NumberSensorConv):
    def decode(self, coordinator, payload, value):
        if value is None or value == "" or value == "0":
            entity_id = f"sensor.{coordinator.vin_sort}_{self.attr}"
            state_obj = coordinator.hass.states.get(entity_id)
            if state_obj and state_obj.state not in ("unknown", "unavailable", "none", "0", ""):
                try:
                    restored = float(state_obj.state)
                    payload[self.attr] = restored
                    return
                except (ValueError, TypeError):
                    pass
            return
        try:
            num_val = float(value)
            if num_val <= 0:
                return
        except (ValueError, TypeError):
            return
        final_value = num_val / self.ratio if hasattr(self, 'ratio') and self.ratio else num_val
        payload[self.attr] = final_value


class ChargingPowerSensorConv(NumberSensorConv):
    def decode(self, client, payload, value):
        try:
            current = float(value)
            voltage = float(get_value(client.data, 'carStatus.voltage', 0))
            if current > 0 and voltage > 0:
                power = (current * voltage) / 1000.0
                payload[self.attr] = round(power, 3)
                return
        except (ValueError, TypeError):
            pass
        payload[self.attr] = 0.0


class SteeringAngleSensorConv(NumberSensorConv):
    def decode(self, client, payload, value):
        try:
            raw_value = float(value)
            if 0 <= raw_value <= 2048:
                payload[self.attr] = round(raw_value, 3)
            elif 2048 < raw_value < 4096:
                payload[self.attr] = round(raw_value - 4096, 3)
            else:
                payload[self.attr] = 0.0
        except (ValueError, TypeError):
            payload[self.attr] = 0.0

class MinValidVoltageSensorConv(NumberSensorConv):
    def decode(self, coordinator, payload, value):
        if value is None or value == "":
            return
        try:
            num_val = float(value)
            if num_val >= 100:
                final_value = num_val / self.ratio if hasattr(self, 'ratio') and self.ratio else num_val
                payload[self.attr] = final_value
        except (ValueError, TypeError):
            pass

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    hass.data.setdefault(entry.entry_id, {})
    hass.data[entry.entry_id].setdefault('entities', {})
    coordinator = StateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.check_auth()
    hass.data[entry.entry_id]['coordinator'] = coordinator

    hass.services.async_register(
        DOMAIN, 'update_status', coordinator.update_from_service,
        schema=vol.Schema({}, extra=vol.ALLOW_EXTRA),
        supports_response=SupportsResponse.OPTIONAL,
    )

    await hass.config_entries.async_forward_entry_setups(entry, SUPPORTED_PLATFORMS)

    return True


class StateCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(
            hass,
            _LOGGER,
            name=f"{entry.entry_id}-coordinator",
            update_interval=timedelta(seconds=4),
        )
        self.entry = entry
        self.data = {}
        self.extra = {}
        self.entities = {}
        self._last_nonzero_values = {}
        self._version = 0             # 每轮数据 +1，用于解码结果缓存
        self._decoded = {}            # 本轮解码结果，每轮只算一次
        self._decoded_version = -1
        self._slow_updated_at = 0.0   # 上次拉取检车/胎压的单调时钟

        from homeassistant.components.sensor import SensorStateClass, SensorDeviceClass
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass
        self.converters = [
            NumberSensorConv('battery', prop='carStatus.batterySoc').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.BATTERY,
                'unit_of_measurement': PERCENTAGE,
            }),
            NumberSensorConv('total_mileage', prop='carStatus.mileage').with_option({
                'icon': 'mdi:counter',
                'state_class': SensorStateClass.TOTAL_INCREASING,
                'device_class': SensorDeviceClass.DISTANCE,
                'unit_of_measurement': UnitOfLength.KILOMETERS,
            }),
            NumberSensorConv('left_mileage', prop='carStatus.leftMileage').with_option({
                'icon': 'mdi:lightning-bolt',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.DISTANCE,
                'unit_of_measurement': UnitOfLength.KILOMETERS,
            }),
            NumberSensorConv('left_mileage_oil', prop='carStatus.oilLeftMileage').with_option({
                'icon': 'mdi:fuel',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.DISTANCE,
                'unit_of_measurement': UnitOfLength.KILOMETERS,
            }),
            NumberSensorConv('avgFuel', prop='carStatus.avgFuel').with_option({
                'icon': 'mdi:fuel',
                'state_class': SensorStateClass.MEASUREMENT,
                'unit_of_measurement': 'L/100km',
            }),
            NonZeroNumberSensorConv('total_hev_mileage', prop='carStatus.hybridMileage').with_option({
                'icon': 'mdi:car-electric',
                'state_class': SensorStateClass.TOTAL_INCREASING,
                'device_class': SensorDeviceClass.DISTANCE,
                'unit_of_measurement': UnitOfLength.KILOMETERS,
            }),
            NumberSensorConv('veh_Spd_AvgDrvn', prop='carStatus.vehSpdAvgDrvn', precision=1).with_option({
                'icon': 'mdi:speedometer',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class':SensorDeviceClass.SPEED,
                'unit_of_measurement': UnitOfSpeed.KILOMETERS_PER_HOUR,
            }),
            NumberSensorConv('oil_level', prop='carStatus.leftFuel').with_option({
                'icon': 'mdi:water-percent',
                'state_class': SensorStateClass.MEASUREMENT,
                'unit_of_measurement': PERCENTAGE,
            }),
            NumberSensorConv('battery_temp', prop='carStatus.batAvgTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('battery_temp_min', prop='carStatus.batMinTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('battery_temp_max', prop='carStatus.batMaxTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('invActTemp', prop='carStatus.invActTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('cdj_temp', prop='carStatus.cdjTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('obc_temp', prop='carStatus.obcTemp').with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            MinValidVoltageSensorConv('battery_voltage', prop='carStatus.voltage', precision=3).with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.VOLTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfElectricPotential.VOLT,
            }),
            NumberSensorConv('battery_health', prop='carStatus.batHealth').with_option({
                'icon': 'mdi:battery-heart-variant',
                'state_class': SensorStateClass.MEASUREMENT,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': PERCENTAGE,
            }),
            NumberSensorConv('battery_SOH', prop='carStatus.batSOH').with_option({
                'icon': 'mdi:battery-heart',
                'state_class': SensorStateClass.MEASUREMENT,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': PERCENTAGE,
            }),
            SensorConv('battery_status', prop='carStatus.batteryStatus').with_option({
                'icon': 'mdi:battery',
            }),
            NumberSensorConv('small_battery_voltage', prop='carStatus.lowBatVol', precision=2).with_option({
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.VOLTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfElectricPotential.VOLT,
            }),

            BoolConv('door_lock', Platform.LOCK, prop='carStatus.doorLockStatus', reverse=True).with_option({
                'icon': 'mdi:car-door-lock',
            }),
            BinarySensorConv('door1_locked', prop='carStatus.door1LockStatus', parent='door_lock'),
            BinarySensorConv('door2_locked', prop='carStatus.door2LockStatus', parent='door_lock'),
            BinarySensorConv('door3_locked', prop='carStatus.door3LockStatus', parent='door_lock'),
            BinarySensorConv('door4_locked', prop='carStatus.door4LockStatus', parent='door_lock'),
            BinarySensorConv('door_lock_status', prop='carStatus.doorLockStatus').with_option({
                'icon': 'mdi:car-door-lock',
                'device_class': BinarySensorDeviceClass.LOCK,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),

            BinarySensorConv('door_status', prop='carStatus.doorOpenStatus').with_option({
                'icon': 'mdi:car-door',
                'device_class': BinarySensorDeviceClass.DOOR,
            }),
            BinarySensorConv('door1_status', prop='carStatus.door1OpenStatus', parent='door_status'),
            BinarySensorConv('door2_status', prop='carStatus.door2OpenStatus', parent='door_status'),
            BinarySensorConv('door3_status', prop='carStatus.door3OpenStatus', parent='door_status'),
            BinarySensorConv('door4_status', prop='carStatus.door4OpenStatus', parent='door_status'),
            BinarySensorConv('tail_door_status', prop='carStatus.tailDoorOpenStatus').with_option({
                'icon': 'mdi:car-door-lock',
                'device_class': BinarySensorDeviceClass.LOCK,
            }),

            BinarySensorConv('window_status', prop='carStatus.windowOpenStatus').with_option({
                'icon': 'mdi:dock-window',
                'device_class': BinarySensorDeviceClass.WINDOW,
            }),
            BinarySensorConv('window1_status', prop='carStatus.window1OpenStatus', parent='window_status'),
            BinarySensorConv('window2_status', prop='carStatus.window2OpenStatus', parent='window_status'),
            BinarySensorConv('window3_status', prop='carStatus.window3OpenStatus', parent='window_status'),
            BinarySensorConv('window4_status', prop='carStatus.window4OpenStatus', parent='window_status'),

            BinarySensorConv('leftTurnLight', prop='carStatus.leftTurnLight').with_option({
                'icon': 'mdi:arrow-left-bold',  
                'device_class': BinarySensorDeviceClass.LIGHT,  
            }),
            BinarySensorConv('rightTurnLight', prop='carStatus.rightTurnLight').with_option({
                'icon': 'mdi:arrow-right-bold',
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            BinarySensorConv('rearFogLight', prop='carStatus.rearFogLight').with_option({
                'icon': 'mdi:car-light-fog',
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            BinarySensorConv('frontFogLight', prop='carStatus.frontFogLight').with_option({
                'icon': 'mdi:car-light-fog',
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            BinarySensorConv('dipHeadLight', prop='carStatus.dipHeadLight').with_option({
                'icon': 'mdi:car-light-high',  
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            BinarySensorConv('lowBeamLight', prop='carStatus.lowBeamLight').with_option({
                'icon': 'mdi:car-light-dimmed',
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            BinarySensorConv('positionLight', prop='carStatus.positionLight').with_option({
                'icon': 'mdi:car-parking-lights',
                'device_class': BinarySensorDeviceClass.LIGHT,
            }),
            
            BinarySensorConv('charging', prop='carStatus.charging').with_option({
                'device_class': BinarySensorDeviceClass.BATTERY_CHARGING,
            }),
            BinarySensorConv('plugging', prop='carStatus.vecChrgingSts').with_option({
                'icon': 'mdi:power-plug',
                'device_class': BinarySensorDeviceClass.PLUG,
            }),
            BinarySensorConv('vec_charge_sts', prop='carStatus.vecChargeSts').with_option({
                'device_class': BinarySensorDeviceClass.BATTERY_CHARGING,
            }),
            NumberSensorConv('left_charge_time', prop='carStatus.leftChargeTime').with_option({
                'icon': 'mdi:timer-sand',
                'state_class': SensorStateClass.MEASUREMENT,
                'unit_of_measurement': UnitOfTime.MINUTES,
            }),
            NumberSensorConv('charging_current', prop='carStatus.obcOtpCur').with_option({
                'icon': 'mdi:current-ac',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.CURRENT,
                'unit_of_measurement': UnitOfElectricCurrent.AMPERE,
            }),
            ChargingPowerSensorConv('charging_power', prop='carStatus.obcOtpCur').with_option({
                'icon': 'mdi:flash',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.POWER,
                'unit_of_measurement': UnitOfPower.KILO_WATT,
            }),
            MapSensorConv('key_status', prop='carStatus.keyStatus', map={
                '0': '无钥匙',
                '1': '已连接',
                '2': '已启动',
            }).with_option({
                'icon': 'mdi:key',
            }),
            MapSensorConv('gear_status', prop='carStatus.autoGearStatus', map={
                '10': 'P',
                '12': 'D',
                '13': 'N',
                '14': 'R',
            }).with_option({
                'icon': 'mdi:car-shift-pattern',
            }),

            MapConv('ac', domain=Platform.CLIMATE, prop='carStatus.acStatus', map={
                '0': 'off',
                '1': 'cool',
                '2': 'heat',
            }).with_option({
                'icon': 'mdi:air-conditioner',
            }),
            NumberSensorConv('current_temperature', prop='carStatus.invActTemp', parent='ac'),
            NumberSensorConv('target_temperature', prop='carStatus.accCntTemp', parent='ac'),

            ButtonConv('search_car', press='async_search_car').with_option({
                'icon': 'mdi:car-search',
            }),
            ButtonConv('tailgate', press='async_control_tailgate').with_option({
                'icon': 'mdi:car-back',
            }),
            Converter('location', Platform.DEVICE_TRACKER).with_option({
                'icon': 'mdi:car',
            }),
            NumberSensorConv('latitude', prop='carStatus.latitude', parent='location', precision=6),
            NumberSensorConv('longitude', prop='carStatus.longitude', parent='location', precision=6),
            NumberSensorConv('battery_level', prop='carStatus.batterySoc', parent='location'),
            SensorConv('vin', prop='carInfo.vin', parent='location'),
            SensorConv('name', prop='carInfo.carName', parent='location'),
            SensorConv('plate', prop='carInfo.carPlate', parent='location'),
            SensorConv('color', prop='carInfo.colorName', parent='location'),
            SensorConv('entity_picture', prop='carInfo.image', parent='location'),
            SensorConv('collect_time', prop='carStatus.collectTime', parent='location'),
            ButtonConv('auth_start', press='async_auth_start').with_option({
                'icon': 'mdi:engine',
            }),
            ProblemConv('engine_power', prop='checkStatus.enginePow', reverse=True).with_option({
                'icon': 'mdi:turbine',
                'device_class': BinarySensorDeviceClass.PROBLEM,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            ProblemConv('engine_temp', prop='checkStatus.engineTemp', reverse=True).with_option({
                'icon': 'mdi:coolant-temperature',
                'device_class': BinarySensorDeviceClass.PROBLEM,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            ProblemConv('abs', prop='checkStatus.absio').with_option({
                'icon': 'mdi:car-brake-abs',
                'device_class': BinarySensorDeviceClass.PROBLEM,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            ProblemConv('power_steering', prop='checkStatus.pwrStrIo').with_option({
                'icon': 'mdi:steering',
                'device_class': BinarySensorDeviceClass.PROBLEM,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('tire_temp', prop='tirePressure.tirTemp').with_option({
                'icon': 'mdi:tire',
                'device_class': SensorDeviceClass.TEMPERATURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('tire_pressure_lf', prop='tirePressure.lfTirPrsVal', ratio=100).with_option({
                'icon': 'mdi:tire',
                'device_class': SensorDeviceClass.PRESSURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfPressure.KPA,
            }),
            NumberSensorConv('tire_pressure_rf', prop='tirePressure.rfTirPrVal', ratio=100).with_option({
                'icon': 'mdi:tire',
                'device_class': SensorDeviceClass.PRESSURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfPressure.KPA,
            }),
            NumberSensorConv('tire_pressure_lr', prop='tirePressure.lrTirPrVal', ratio=100).with_option({
                'icon': 'mdi:tire',
                'device_class': SensorDeviceClass.PRESSURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfPressure.KPA,
            }),
            NumberSensorConv('tire_pressure_rr', prop='tirePressure.rrTirPrVal', ratio=100).with_option({
                'icon': 'mdi:tire',
                'device_class': SensorDeviceClass.PRESSURE,
                'entity_category': EntityCategory.DIAGNOSTIC,
                'unit_of_measurement': UnitOfPressure.KPA,
            }),
            SteeringAngleSensorConv('strWhAng', prop='carStatus.strWhAng', precision=3).with_option({
                'icon': 'mdi:steering',  
                'state_class': SensorStateClass.MEASUREMENT,  
                'device_class': None,      
            }),

            # ===== 观察实体：诊断分类 + obs_ 前缀，仅用于数据观察，不影响现有实体 =====
            BinarySensorConv('obs_window_status', prop='carStatus.windowStatus').with_option({
                'icon': 'mdi:dock-window',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_window1_status', prop='carStatus.window1Status').with_option({
                'icon': 'mdi:dock-window',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_window2_status', prop='carStatus.window2Status').with_option({
                'icon': 'mdi:dock-window',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_window3_status', prop='carStatus.window3Status').with_option({
                'icon': 'mdi:dock-window',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_window4_status', prop='carStatus.window4Status').with_option({
                'icon': 'mdi:dock-window',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_tail_door_lock', prop='carStatus.tailDoorLockStatus').with_option({
                'icon': 'mdi:car-door-lock',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_left_sliding_door', prop='carStatus.leftSlidingDoorStatus').with_option({
                'icon': 'mdi:car-door',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('obs_right_sliding_door', prop='carStatus.rightSlidingDoorStatus').with_option({
                'icon': 'mdi:car-door',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('charging_connector', prop='carStatus.wireConnect').with_option({
                'icon': 'mdi:ev-plug-type2',
            }),
            BinarySensorConv('obs_sentinel_mode', prop='carStatus.sentinelModeStatus').with_option({
                'icon': 'mdi:shield-account',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_window1_degree', prop='carStatus.window1OpenDegree').with_option({
                'icon': 'mdi:window-closed-variant',
                'unit_of_measurement': PERCENTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_window2_degree', prop='carStatus.window2OpenDegree').with_option({
                'icon': 'mdi:window-closed-variant',
                'unit_of_measurement': PERCENTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_window3_degree', prop='carStatus.window3OpenDegree').with_option({
                'icon': 'mdi:window-closed-variant',
                'unit_of_measurement': PERCENTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_window4_degree', prop='carStatus.window4OpenDegree').with_option({
                'icon': 'mdi:window-closed-variant',
                'unit_of_measurement': PERCENTAGE,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('current', prop='carStatus.current').with_option({
                'icon': 'mdi:current-ac',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.CURRENT,
                'unit_of_measurement': UnitOfElectricCurrent.AMPERE,
            }),
            NumberSensorConv('obs_charge_power', prop='carStatus.chargePower').with_option({
                'icon': 'mdi:flash',
                'unit_of_measurement': UnitOfPower.KILO_WATT,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_left_battery_power', prop='carStatus.leftBatteryPower').with_option({
                'icon': 'mdi:battery',
                'unit_of_measurement': 'kWh',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_interior_temperature', prop='carStatus.interiorTemperature').with_option({
                'icon': 'mdi:thermometer',
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('motor_temperature', prop='carStatus.tmActTemp').with_option({
                'icon': 'mdi:thermometer',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.TEMPERATURE,
                'unit_of_measurement': UnitOfTemperature.CELSIUS,
            }),
            NumberSensorConv('accelerator_pedal_pos', prop='carStatus.accActPos').with_option({
                'icon': 'mdi:gauge',
                'state_class': SensorStateClass.MEASUREMENT,
                'unit_of_measurement': PERCENTAGE,
            }),
            BinarySensorConv('brake_pedal', prop='carStatus.brakPedalPos').with_option({
                'icon': 'mdi:car-brake-alert',
            }),
            NumberSensorConv('obs_yester_mileage', prop='carStatus.yesterMileage').with_option({
                'icon': 'mdi:counter',
                'unit_of_measurement': UnitOfLength.KILOMETERS,
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            NumberSensorConv('obs_intelligent_switch', prop='carStatus.intelligentCarSwitch').with_option({
                'icon': 'mdi:power',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            BinarySensorConv('charge_indicator', prop='carStatus.vecChrgStsIndOn').with_option({
                'icon': 'mdi:ev-station',
            }),
            SensorConv('obs_recharge_status', prop='carStatus.rechargeStatus').with_option({
                'icon': 'mdi:ev-station',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('obs_battery_indicate', prop='carStatus.batteryIndicate').with_option({
                'icon': 'mdi:battery',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('obs_status', prop='carStatus.status').with_option({
                'icon': 'mdi:car',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('obs_status_name', prop='carStatus.statusName').with_option({
                'icon': 'mdi:car',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('obs_status_toast', prop='carStatus.statusToast').with_option({
                'icon': 'mdi:message-alert',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),

            # ===== 抓包新增 API 的观察实体 =====
            NumberSensorConv('yesterday_trip', prop='yesterdayInfo.trip').with_option({
                'icon': 'mdi:map-marker-distance',
                'state_class': SensorStateClass.MEASUREMENT,
                'device_class': SensorDeviceClass.DISTANCE,
                'unit_of_measurement': UnitOfLength.KILOMETERS,
            }),
            BinarySensorConv('obs_ban_recharge', prop='carHealth.banRecharge').with_option({
                'icon': 'mdi:battery-off',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
            SensorConv('obs_charging_alert', prop='chargingWarning.chargingStatus').with_option({
                'icon': 'mdi:alert',
                'entity_category': EntityCategory.DIAGNOSTIC,
            }),
        ]

    @property
    def access_token(self):
        return self.entry.data.get(CONF_ACCESS_TOKEN, '')

    @property
    def client_id(self):
        return self.entry.data.get(CONF_CLIENT_ID, '')

    @property
    def client_secret(self):
        return self.entry.data.get(CONF_CLIENT_SECRET, '')

    @property
    def car_info(self):
        return self.data.get('carInfo') or {}

    @property
    def car_status(self):
        return self.data.get('carStatus') or {}

    @property
    def car_name(self):
        return self.car_info.get('carName', '')

    @property
    def vin(self):
        return self.car_info.get('vin', '')

    @property
    def vin_sort(self):
        vin = f'{self.vin}'.lower()
        if not vin:
            return DOMAIN
        return f'{vin[:6]}_{vin[-6:]}'

    @property
    def model(self):
        name = self.car_info.get('carTypeName', '')
        model = self.car_info.get('model', '')
        level = self.car_info.get('level', '')
        colorName = self.car_info.get('colorName', '')
        return f'{name} {model} {level} {colorName}'.strip()

    async def update_from_service(self, call: ServiceCall):
        data = call.data
        await self.async_request_refresh()
        return self.data

    async def check_auth(self):
        code = self.extra.get('errorCode')
        if code == '500009':
            msg = self.extra.get('errorMessage') or '登陆失效'
            raise IntegrationError(msg)

    async def _async_update_data(self):
        result = await self.async_request('userCarRelation/queryDefaultCarStatus')
        data = result.pop('data', None) or {}
        self.data.update(data)
        self.extra = result

        await self.async_update_slow_data()

        # 数据已更新：递增版本号让解码缓存失效，然后统一推送一次。
        # 原来这一步是 52 个实体各自在 _handle_coordinator_update 里各做一遍。
        self._version += 1
        self.push_state(self.decoded)
        return self.data

    async def async_update_slow_data(self):
        """慢数据：检车 + 胎压 + 昨日行程 + 车辆健康 + 充电告警。

        距上次拉取满 SLOW_UPDATE_INTERVAL 秒才再拉一次。
        原来是 `now().minute % 10 == 0` 触发，同一分钟内若被服务调用或手动刷新
        再次进入就会重复请求；改成单调时钟门控同时修掉了这个重复。
        各接口互不依赖，并发拉取把等待从 N×RTT 压到 1×RTT。
        """
        if 'checkStatus' in self.data:
            if time.monotonic() - self._slow_updated_at < SLOW_UPDATE_INTERVAL:
                return
        self._slow_updated_at = time.monotonic()
        await asyncio.gather(
            self.async_update_check(),
            self.async_update_tire(),
            self.async_update_yesterday(),
            self.async_update_health(),
            self.async_update_charging_warning(),
            return_exceptions=True,
        )

    async def async_auth_start(self):
        result = await self.async_request('car/control/ignition/authorize', json={
            'vin': self.vin,
        })
        data = result.get('data') or {}
        return data

    async def async_search_car(self):
        result = await self.async_request('car/control/searchCar', json={
            'vin': self.vin,
        })
        data = result.get('data') or {}
        return data

    async def async_control_tailgate(self):
        result = await self.async_request('car/control/tailgate', json={
            'vin': self.vin,
            'status': '0',
        })
        data = result.get('data') or {}
        return data

    async def async_control_window(self, status=0):
        result = await self.async_request('car/control/window', json={
            'vin': self.vin,
            'status': status,
        })
        data = result.get('data') or {}
        return data

    async def async_update_check(self):
        result = await self.async_request('car/check/all', data={
            'vin': self.vin,
        })
        data = result.pop('data', None) or {}
        self.data['checkStatus'] = data
        return data

    async def async_update_tire(self):
        result = await self.async_request('car/info/tire/pressure', json={
            'vin': self.vin,
        })
        data = result.pop('data', None) or {}
        self.data['tirePressure'] = data
        return data

    async def async_update_yesterday(self):
        """昨日行程：走 600 秒慢数据通道。"""
        result = await self.async_request('car/yesterday/mileage', json={})
        data = result.pop('data', None) or {}
        self.data['yesterdayInfo'] = data
        return data

    async def async_update_health(self):
        """车辆健康状态：随慢数据通道刷新。"""
        result = await self.async_request('car/info/health', json={})
        data = result.pop('data', None) or {}
        self.data['carHealth'] = data
        return data

    async def async_update_charging_warning(self):
        """充电告警状态：随慢数据通道刷新，vin 走查询参数。"""
        result = await self.async_request(
            'car/warning/charging/query', params={'vin': self.vin},
        )
        data = result.pop('data', None) or {}
        self.data['chargingWarning'] = data
        return data

    async def async_request(self, api: str, **kwargs):
        timestamp = int(time.time() * 1000)
        kwargs.setdefault('url', f'{API_BASE}/{api.lstrip("/")}')
        kwargs.setdefault('method', 'POST')
        kwargs['headers'] = {
            'Accept': 'application/json',
            'Content-Type': 'application/json; charset=UTF-8',
            'User-Agent': 'okhttp/4.9.0',
            'channel': 'linglingbang',
            'platformNo': 'Android',
            'appVersionCode': '1691',
            'version': 'V8.2.17',
            'imei': 'a-c62b2f538bf34758',
            'imsi': 'unknown',
            'deviceModel': 'MI 8',
            'deviceBrand': 'Xiaomi',
            'deviceType': 'Android',
            'accessChannel': '1',
            'sgmwaccesstoken': self.access_token,
            'sgmwtimestamp': str(timestamp),
            'sgmwnonce': sgmwnonce,
            'sgmwclientid': self.client_id,
            'sgmwclientsecret': self.client_secret,
            'sgmwappcode': sgmwappcode,
            'sgmwappversion': sgmwappversion,
            'sgmwsystem': sgmwsystem,
            'sgmwsystemversion': sgmwsystemversion,
            'sgmwsignature': self.get_sign(timestamp, sgmwnonce),
            **kwargs.get('headers', {}),
        }
        try:
            res = await async_get_clientsession(self.hass).request(
                **kwargs,
                timeout=aiohttp.ClientTimeout(total=30),
            )
        except Exception as err:
            _LOGGER.error('Request %s error: %s', api, err)
            return {}
        text = await res.text() or ''
        try:
            result = json.loads(text) or {}
        except (TypeError, ValueError) as exc:
            _LOGGER.error('Response from %s error: %s', api, [exc, text])
            return {}
        _LOGGER.debug('Request %s result: %s', api, [result, kwargs])
        return result

    def get_sign(self, timestamp, nonce):
        sign_str = (self.access_token +
                    str(timestamp) +
                    nonce +
                    self.client_id +
                    self.client_secret +
                    sgmwappcode +
                    sgmwappversion +
                    sgmwsystem +
                    sgmwsystemversion)
        return hashlib.sha256(sign_str.encode()).hexdigest().lower()

    def decode(self, data: dict) -> dict:
        payload = {}
        for conv in self.converters:
            prop = conv.prop or conv.attr
            value = get_value(data, prop, None)
            if prop is None:
                continue
            conv.decode(self, payload, value)
        return payload

    @property
    def decoded(self) -> dict:
        """本轮数据的解码结果（带版本缓存）。

        原来每个实体的 update() 都独立调用一次 decode()，即 52 次 × 75 条转换器；
        按 _version 缓存后每轮刷新只解码一次。
        """
        if self._decoded_version != self._version:
            self._decoded = self.decode(self.data)
            self._decoded_version = self._version
        return self._decoded

    def push_state(self, value: dict):
        if not value:
            return
        attrs = value.keys()

        for entity in self.entities.values():
            if not entity.added:
                continue
            if not (entity.subscribed_attrs & attrs):
                continue
            # 只有值真的变了才写状态：async_write_ha_state 每次都要重建 State、
            # 比较属性并清一次 cached_property，而车停着时多数实体根本不变化。
            if entity.async_set_state(value):
                entity.async_write_ha_state()

    def subscribe_attrs(self, conv: Converter):
        attrs = {conv.attr}
        if conv.childs:
            attrs |= set(conv.childs)
        attrs.update(c.attr for c in self.converters if c.parent == conv.attr)
        return attrs


class XEntity(CoordinatorEntity):
    log = _LOGGER
    added = False
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, coordinator: StateCoordinator, conv: Converter, option=None):
        super().__init__(coordinator)
        self.conv = conv
        self.attr = conv.attr
        self.hass = coordinator.hass
        self.entry = coordinator.entry
        self._option = option or {}
        if hasattr(conv, 'option'):
            self._option.update(conv.option or {})
        self.entity_id = f'{conv.domain}.{coordinator.vin_sort}_{conv.attr}'
        self._attr_unique_id = f'{DOMAIN}-{self.entry.entry_id}-{self.attr}'
        self._attr_icon = self._option.get('icon')
        self._attr_device_class = self._option.get('device_class')
        self._attr_entity_picture = self._option.get('entity_picture')
        self._attr_entity_category = self._option.get('entity_category')
        self._attr_translation_key = self._option.get('translation_key', conv.attr)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.vin)},
            name=coordinator.car_name,
            model=coordinator.model,
        )
        self._attr_entity_registry_enabled_default = conv.enabled is not False
        self._attr_extra_state_attributes = {}
        # 主状态值。HA 的 Entity 有同名类属性（默认 STATE_UNKNOWN），这里显式初始化，避免依赖 HA 内部实现
        self._attr_state = None
        self._vars = {}
        self.subscribed_attrs = coordinator.subscribe_attrs(conv)
        coordinator.entities[conv.attr] = self

    @property
    def vin(self):
        return self.coordinator.vin

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if hasattr(self, 'async_get_last_state'):
            state: State = await self.async_get_last_state()
            if state:
                self.async_restore_last_state(state.state, state.attributes)

        self.added = True
        # 只填自己的状态并写一次。原来调用 update() 会让每个实体各触发一次
        # 全量解码 + 全量推送（N 个实体 = N 次 O(N) 的工作）。
        self.async_set_state(self.coordinator.decoded)
        self.async_write_ha_state()

    @callback
    def async_restore_last_state(self, state: str, attrs: dict):
        self._attr_state = state

    @callback
    def async_set_state(self, data: dict) -> bool:
        """把本轮数据写进实体，返回主状态或附加属性是否发生变化。"""
        if hasattr(self.conv, 'option'):
            self._option.update(self.conv.option or {})
        changed = False
        if self.attr in data and data[self.attr] != self._attr_state:
            self._attr_state = data[self.attr]
            self._attr_entity_picture = self._option.get('entity_picture')
            changed = True
        for k in self.subscribed_attrs:
            if k not in data:
                continue
            if self._attr_extra_state_attributes.get(k) != data[k]:
                self._attr_extra_state_attributes[k] = data[k]
                changed = True
        return changed

    @callback
    def _handle_coordinator_update(self) -> None:
        """刷新统一由 StateCoordinator._async_update_data 推送，此处不重复计算。"""
        return
