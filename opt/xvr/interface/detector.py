# -*- coding: utf-8 -*-
#########################################################
# SERVICE : detector.py                                 #
#           detect motion via ONVIF interface           #
#                                                       #
#           I. Helwegen 2024                            #
#########################################################

####################### IMPORTS #########################
import asyncio
from datetime import timedelta
import logging
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import onvif
import os.path
from threading import Thread, Lock, Event
import time
from common.common import common
import weakref
#########################################################

####################### GLOBALS #########################
UNKNOWN                 = -1
SUBSCRIPTION_TIME       = timedelta(minutes=1)
WAIT_TIME               = timedelta(seconds=1)

WEBHOOK_DEFAULT_PORT    = 2021 #8080
WEBHOOK_BASE_PATH       = "/onvif/webhook"

WEBHOOK_TERM_TIME       = 5*60
WEBHOOK_TERM_TIME_ISO   = f"PT{WEBHOOK_TERM_TIME}S"

# Map Tapo ONVIF topic keywords to friendly event names
TOPIC_FILTERS = {
    "Motion": "motion",
    "People": "person",
    "PeopleDetector": "person",
    "PeopleDetect": "person",
    "Person": "person",
    "TPSmartEventDetector/TPSmartEvent": "person",
    "PetDetector": "pet",
    "Pet": "pet",
    "DogCatDetect": "pet",
    "VehicleDetector": "vehicle",
    "VehicleDetect": "vehicle",
    "Vehicle": "vehicle",
    "ParcelDetect": "parcel",
}
#########################################################

###################### FUNCTIONS ########################

#########################################################

#########################################################
# Class : detector                                      #
#########################################################
class detector(Thread):
    DetectorInstances = weakref.WeakValueDictionary()
    webhookport = WEBHOOK_DEFAULT_PORT
    WebhookServer = None

    def __init__(self, basename, camname, settings, webhookPort = WEBHOOK_DEFAULT_PORT, callback = None, loglevel = logging.CRITICAL):
        self.logger = logging.getLogger('{}.detector [{}]'.format(basename, camname))
        self.detect = {"motion": UNKNOWN, "pet": UNKNOWN, "vehicle": UNKNOWN, "person": UNKNOWN, "parcel": UNKNOWN}
        self.camname = camname
        self.settings = settings
        self.webhookport = webhookPort
        self.callback = callback
        logging.getLogger("zeep").setLevel(loglevel)
        logging.getLogger("httpx").setLevel(loglevel)
        self.mutex = Lock()
        self.term = Event()
        self.term.clear()
        self.retries = 0
        self.DetectorInstances[camname] = self
        Thread.__init__(self)

    def __del__(self):
        del self.term
        del self.logger

    def resetValue(self, topictype):
        with self.mutex:
            if topictype in self.detect:
                self.detect[topictype] = UNKNOWN

    def subscription_lost(self):
        self.logger.info("subscription lost")
        self.retries += 1
 
    @classmethod
    def SetupListeners(cls):
        routes = {}
        for camname, instance in cls.DetectorInstances.items():
            path = f"{WEBHOOK_BASE_PATH}/{camname.replace(" ", "_")}"
            if common.getsetting(instance.settings, "onvifwebhook", True):
                routes[path] = camname
                instance.logger.debug(f"Webhook listener active at {path}")

        if routes:
            handler_cls = detector.WebhookListener(routes)
            cls.WebhookServer = ThreadingHTTPServer(("0.0.0.0", cls.webhookport), handler_cls)
            server_thread = threading.Thread(target=cls.WebhookServer.serve_forever, daemon=True)
            server_thread.start()
        else:
            cls.WebhookServer = None

    @classmethod
    def CleanupListeners(cls):
        if cls.WebhookServer is not None:
            cls.WebhookServer.shutdown()
            cls.WebhookServer.server_close()
            cls.WebhookServer = None

    @classmethod
    def checkvalue(cls, detect, topictype, value):
        changed = False
        if detect[topictype] != value:
            changed = True
            detect[topictype] = value
        return changed

    @classmethod
    def parseWebhookEvents(cls, instance, xml_bytes: bytes) -> list[dict]:
        """Parses ONVIF SOAP Notify XML and returns only motion, person, pet, vehicle or parcelevents."""
        filtered_events = []
        root = ET.fromstring(xml_bytes)

        for msg in root.findall(".//{*}NotificationMessage"):
            topic_el = msg.find(".//{*}Topic")
            topic = topic_el.text.strip() if (topic_el is not None and topic_el.text) else ""

            # Match topic against our desired detection categories
            topictype = next(
                (label for keyword, label in TOPIC_FILTERS.items() if keyword in topic),
                None,
            )
            if not topictype:
                continue  # Ignore non-matching system/tamper/audio events

            # Extract SimpleItem key/values (e.g., IsMotion="true", IsPeople="true", State="true")
            value = False
            for item in msg.findall(".//{*}SimpleItem"):
                itemName = item.attrib.get("Name")
                itemValue = item.attrib.get("Value")
                if itemName:
                    if str(itemValue).lower() == "true":
                        value = True
            with instance.mutex:
                if detector.checkvalue(instance.detect, topictype, value):
                    if instance.callback:
                        types = common.getsetting(instance.settings, "onviftype", [])
                        if topictype in types:
                            instance.callback(topictype, instance.detect[topictype])
                    instance.logger.debug(f"{topictype}: {instance.detect[topictype]}")

    @classmethod
    def WebhookListener(cls, routes: dict[str, str]):
        class WebhookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                path = self.path.split("?", 1)[0]
                instance = cls.DetectorInstances.get(routes.get(path))
                if not instance:
                    self.send_response(404)
                    self.end_headers()
                    return

                content_length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(content_length) if content_length > 0 else b""

                try:
                    detector.parseWebhookEvents(instance, body)
                except Exception as e:
                    instance.logger.error("XML parse error")

                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):
                # Silence default per-request access logs
                return

        return WebhookHandler
    
    @classmethod    
    def parsePullPointEvents(cls, camname, messages):
        instance = cls.DetectorInstances.get(camname)
        if not instance:
            return
        
        if 'NotificationMessage' in messages:
            for nm in messages['NotificationMessage']:
                tp = nm["Topic"]["_value_1"].split(":")
                if len(tp) > 1:
                    topic = tp[1]
                else:
                    topic = tp[0]
                mes = nm["Message"]["_value_1"]
                topictype = next(
                    (label for keyword, label in TOPIC_FILTERS.items() if keyword in topic),
                    None,
                )
                if topictype:
                    value = mes.Data.SimpleItem[0].Value == "true"
                    with instance.mutex:
                        if detector.checkvalue(instance.detect, topictype, value):
                            if instance.callback:
                                types = common.getsetting(instance.settings, "onviftype", [])
                                if topictype in types:
                                    instance.callback(topictype, instance.detect[topictype])
                            instance.logger.debug(f"{topictype}: {instance.detect[topictype]}")

    async def webhookEvents(self, mycam):
        try:
            notification_service = await mycam.create_notification_service()
        except Exception as e:
            self.retries += 1
            if self.retries == 1:
                self.logger.error("Cannot create notification service")
            return

        callback_url = f"http://{common.getIP()}:{self.webhookport}{WEBHOOK_BASE_PATH}/{self.camname.replace(" ", "_")}"
        sub_params = {
            "ConsumerReference": {"Address": callback_url},
            "InitialTerminationTime": WEBHOOK_TERM_TIME_ISO,
        }
        self.logger.info(f"Callback URL: {callback_url}")

        self.logger.info("Subscribing")
        self.retries = 0
        while (not self.term.is_set()) and (not self.retries):
            try:
                resp = await notification_service.Subscribe(sub_params)
                addr = resp.SubscriptionReference.Address._value_1
                self.logger.debug(f"Subscribed: {addr} | Expires (UTC): {resp.TerminationTime}")
            except Exception as e:
                self.retries += 1
                if self.retries == 1:
                    self.logger.error("Cannot subscribe to notification service")

            await asyncio.sleep(WEBHOOK_TERM_TIME*0.8)  # Re-subscribe every 4 minutes

        self.logger.info("shutdown")

    async def pullpointEvents(self, mycam):
        try:
            manager = await mycam.create_pullpoint_manager(SUBSCRIPTION_TIME, self.subscription_lost)
            await manager.set_synchronization_point()
        
            pullpoint = manager.get_service()
        except:
            self.retries += 1
            if self.retries == 1:
                self.logger.error("Cannot create pullpoint")
            return
            
        self.logger.info("Listening")
        self.retries = 0
        while (not self.term.is_set()) and (not self.retries):
            try:
                messages = await pullpoint.PullMessages({"MessageLimit": 100, "Timeout": WAIT_TIME})
                detector.parsePullPointEvents(self.camname, messages)
            except:
                self.retries += 1
                if self.retries == 1:
                    self.logger.error("Cannot retrieve (pull) messages")

        self.logger.info("shutdown")
        try:
            await manager.shutdown()
        except:
            pass

    async def events(self):
        try:
            mycam = onvif.ONVIFCamera(common.getsetting(self.settings, "host"), 
                                      common.getsetting(self.settings, "onvifport", 2020), 
                                      common.getsetting(self.settings, "username"), 
                                      common.getsetting(self.settings, "password"), 
                                      wsdl_dir=f"{os.path.dirname(onvif.__file__)}/wsdl/")
            await mycam.update_xaddrs()
        except:
            self.retries += 1
            if self.retries == 1:
                self.logger.error("Cannot connect to camera")
            return

        if common.getsetting(self.settings, "onvifwebhook", True):
            await self.webhookEvents(mycam)
        else:
            await self.pullpointEvents(mycam)

        try:
            await mycam.close()
        except: 
            pass
        
    def run(self):
        if not common.getsetting(self.settings, "onvifdetect", True):
            self.logger.debug("No detection as onvifdetect is not enabled")
            return
        loop = asyncio.new_event_loop()
        while not self.term.is_set():
            if self.retries > 10:
                time.sleep(1)
            loop.run_until_complete(self.events())
        
    def terminate(self):
        self.term.set()
#########################################################
          
######################### MAIN ##########################
if __name__ == "__main__":
    pass
