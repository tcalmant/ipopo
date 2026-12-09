#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests that the iPOPO service and the components take their internal locks in a
consistent order, and that a component validates only once its fields are injected.

:author: Thomas Calmant
"""

import copy
import inspect
import logging
import math
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

import pelix.ipopo.core
import pelix.ipopo.instance
from pelix.framework import FrameworkFactory
from pelix.ipopo import decorators
from pelix.ipopo.constants import IPOPO_LOCK_WAIT_WARNING, IPopoEvent, use_ipopo
from pelix.ipopo.core import _parse_lock_wait_warning
from pelix.ipopo.instance import StoredInstance, _WatchedLock
from pelix.ipopo.waiting import IPopoWaitingList
from tests.ipopo import install_ipopo
from tests.lock_order import PELIX_DIR, LockCycle, LockOrderRecorder

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------

# Bound of the interleaving waits and of the final joins, in seconds
WAIT = 1
JOIN_TIMEOUT = 10

# Time a thread waits for a lock before reporting a lock order cycle, in seconds
CYCLE_TIMEOUT = 3
# A deadlocked framework cannot be stopped and its module-level state would hang the next tests: the
# deadlock-prone cases run in a subprocess, which prints OK when all its checks hold, else why it failed
# (DEADLOCK when its threads stay blocked, NOT INTERLEAVED when the forced interleaving did not happen)
SUBPROCESS_PRELUDE = f"""
import os, sys, threading
from pelix.framework import FrameworkFactory
from pelix.ipopo.decorators import ComponentFactory, Invalidate, Provides, Requires, Validate
from pelix.ipopo.instance import StoredInstance
from tests.ipopo import install_ipopo
WAIT, JOIN_TIMEOUT = {WAIT}, {JOIN_TIMEOUT}
fw = FrameworkFactory.get_framework()
fw.start()
ctx = fw.get_bundle_context()
ipopo = install_ipopo(fw)
errors = []

def fail(message):
    print(message, flush=True)
    os._exit(1)

def check(condition, message):
    if not condition:
        fail(message)

def wait_interleaved(event):
    check(event.wait(WAIT), "NOT INTERLEAVED")

def thread(target, *args, name=None):
    def run():
        try:
            target(*args)
        except BaseException as ex:
            errors.append(f"{{threading.current_thread().name}}: {{ex!r}}")
    t = threading.Thread(target=run, name=name, daemon=True)
    t.start()
    return t

def join_all(threads):
    for t in threads:
        t.join(JOIN_TIMEOUT)
    check(not any(t.is_alive() for t in threads), "DEADLOCK")
    check(not errors, f"ERROR {{errors}}")

def state(name):
    return ipopo.get_instance_details(name)["state"]
"""

# Defect 4: an application thread calls iPOPO on component "c" while the @Validate of "c", run by a
# service event in thread W, calls iPOPO too. The component lock is wrapped to tell when the application
# thread is about to wait for it, i.e. while it holds what it took before. The readers do not wait for that
# lock: they must return during the @Validate.
D4_SCRIPT = """
from pelix.ipopo.decorators import get_factory_context
app_call, validate_call = sys.argv[1:3]
in_validate = threading.Event()
app_waiting = threading.Event()

@ComponentFactory("Child")
class Child:
    pass

@ComponentFactory("F")
@Requires("_a", "dep.a")
class F:
    @Validate
    def validate(self, context):
        in_validate.set()
        wait_interleaved(app_waiting)
        if validate_call == "instantiate":
            ipopo.instantiate("Child", "child", {})
        elif validate_call == "reconfigure":
            ipopo.reconfigure("c", {"answer": 42})
        elif validate_call == "factories":
            check(ipopo.is_registered_factory("Child"), "Child not registered")
            check("Child" in ipopo.get_factories(), "Child not listed")
            check(ipopo.get_factory_bundle("Child") is ctx.get_bundle(), "wrong bundle")
            check(ipopo.get_factory_details("Child")["name"] == "Child", "wrong details")
            check(ipopo.get_instances_providing("dep.a") == [], "unexpected provider")
        elif validate_call == "waiting":
            check(ipopo.get_waiting_components() == [], "unexpected waiting component")
        else:
            ipopo.get_instances()

class SignalingLock:
    def __init__(self, lock):
        self.lock = lock
    def __enter__(self):
        if threading.current_thread().name == "app":
            app_waiting.set()
        return self.lock.__enter__()
    def __exit__(self, *args):
        return self.lock.__exit__(*args)
    def acquire(self, *args, **kwargs):
        return self.lock.acquire(*args, **kwargs)
    def release(self):
        self.lock.release()

class HandlerFactory:
    def get_handlers(self, component_context, instance):
        return ()

handler_properties = {"ipopo.handler.id": "test.handler"}
handler = ctx.register_service("ipopo.handler.factory", HandlerFactory(), handler_properties)
get_factory_context(F).set_handler("test.handler", None)
ipopo.register_factory(ctx, F)
ipopo.register_factory(ctx, Child)
ipopo.instantiate("F", "c", {})
stored = ipopo._IPopoService__instances["c"]
stored._lock = SignalingLock(stored._lock)
w = thread(ctx.register_service, "dep.a", object(), {}, name="W")
wait_interleaved(in_validate)
results = []
call = {
    "details": ipopo.get_instance_details,
    "properties": ipopo.get_instance_properties,
    "kill": ipopo.kill,
    "invalidate": ipopo.invalidate,
    "unregister": lambda _: ipopo.unregister_factory("F"),
    "handler": lambda _: handler.unregister(),
}[app_call]
def app():
    results.append(call("c"))
    app_waiting.set()

a = thread(app, name="app")
join_all([w, a])
if app_call in ("kill", "unregister", "handler"):
    check(not ipopo.is_registered_instance("c"), "c not killed")
    check(app_call != "handler" or [w[0] for w in ipopo.get_waiting_components()] == ["c"], "c not waiting")
else:
    expected = StoredInstance.INVALID if app_call == "invalidate" else StoredInstance.VALID
    check(state("c") == expected, f"c in state {state('c')}")
is_dict = app_call in ("details", "properties")
check(results and (isinstance(results[0], dict) or not is_dict), f"result {results}")
check(app_call != "details" or results[0]["state"] == StoredInstance.VALIDATING, f"result {results}")
check(validate_call != "instantiate" or ipopo.is_registered_instance("child"), "child not instantiated")
fw.stop()
print("OK")
"""

# Two components providing a service each other optionally requires, instantiated then killed in
# parallel: their callbacks wait for each other, which deadlocks unless those operations are serialized
MUTUAL_PROVIDERS_SCRIPT = """
barrier = threading.Barrier(2)

def wait_other():
    try:
        barrier.wait(WAIT)
    except threading.BrokenBarrierError:
        pass

def make(name, provided, required):
    @ComponentFactory(name)
    @Provides(provided)
    @Requires("_other", required, optional=True)
    class Mutual:
        @Validate
        def validate(self, context):
            wait_other()

        @Invalidate
        def invalidate(self, context):
            wait_other()
    return Mutual

ipopo.register_factory(ctx, make("A", "svc.a", "svc.b"))
ipopo.register_factory(ctx, make("B", "svc.b", "svc.a"))
barrier.reset()
join_all([thread(ipopo.instantiate, f, f + "-0", {}) for f in "AB"])
check(state("A-0") == state("B-0") == StoredInstance.VALID, "not both valid")
barrier.reset()
join_all([thread(ipopo.kill, f + "-0") for f in "AB"])
check(not ipopo.get_instances(), f"not both killed: {ipopo.get_instances()}")
fw.stop()
print("OK")
"""

# The name of a component being killed cannot be reused before the end of its @Invalidate: the kill by
# name done when that callback raises a FrameworkException cannot reach a new component
NAME_REUSE_SCRIPT = """
in_invalidate = threading.Event()
reused = threading.Event()
reused_during_invalidate = []

@ComponentFactory("reused-factory")
class Reused:
    first = True

    @Invalidate
    def invalidate(self, context):
        if self.first:
            in_invalidate.set()
            # Bounded wait: the instantiate() of the name must block until the end of the kill
            reused_during_invalidate.append(reused.wait(WAIT))
            raise FrameworkException("kill me by name", False)

new_instance = []

def reuse():
    Reused.first = False
    new_instance.append(ipopo.instantiate("reused-factory", "n", {}))
    reused.set()

ipopo.register_factory(ctx, Reused)
ipopo.instantiate("reused-factory", "n", {})
killer = thread(ipopo.kill, "n")
wait_interleaved(in_invalidate)
join_all([killer, thread(reuse)])
check(reused_during_invalidate == [False], "name reused during the kill")
check(ipopo.get_instance("n") is new_instance[0], "new instance killed")
fw.stop()
print("OK")
"""

# The waiting list instantiates its components from the REGISTERED event of their factory, sent under the
# factories lock, while instantiate() and unregister_factory() take the instances lock first: they must
# neither deadlock with the registration nor run before its end
REGISTRATION_SCRIPT = """
from pelix.ipopo.constants import IPopoEvent
from pelix.ipopo.waiting import IPopoWaitingList

ctx.install_bundle("pelix.ipopo.waiting").start()
waiting = ctx.get_service(ctx.get_service_reference(IPopoWaitingList))
events = []
others = []

@ComponentFactory("late-factory")
class Late:
    pass

@ComponentFactory("other-factory")
class Other:
    pass

class Listener:
    def handle_ipopo_event(self, event):
        events.append((event.get_kind(), event.get_component_name()))
        if event.get_kind() == IPopoEvent.REGISTERED:
            others.append(thread(ipopo.instantiate, "other-factory", "other"))
            others.append(thread(ipopo.unregister_factory, "late-factory"))
            # Let them reach the locks of the registration
            others[0].join(.2)
            check(others[0].is_alive(), "NOT INTERLEAVED")

ipopo.register_factory(ctx, Other)
# The listener must be called before the waiting list
ipopo.remove_listener(waiting)
ipopo.add_listener(Listener())
ipopo.add_listener(waiting)
waiting.add("late-factory", "late")
join_all([thread(ipopo.register_factory, ctx, Late)])
join_all(others)
expected = [(IPopoEvent.REGISTERED, None), (IPopoEvent.INSTANTIATED, "late"), (IPopoEvent.VALIDATED, "late")]
check(events[:3] == expected, f"events during the registration: {events}")
check((IPopoEvent.UNREGISTERED, None) in events, f"factory not unregistered: {events}")
check(ipopo.is_registered_instance("other"), "component not instantiated")
fw.stop()
print("OK")
"""

# Stopping the bundle of a factory must wait for the end of the @Invalidate of a component being killed
# by another thread
BUNDLE_STOP_SCRIPT = """
bundle = ctx.install_bundle("tests.framework.simple_bundle")
bundle.start()
in_invalidate = threading.Event()
stopped = threading.Event()
stopped_during_invalidate = []

@ComponentFactory("stopped-factory")
class Stopped:
    @Invalidate
    def invalidate(self, context):
        in_invalidate.set()
        # Bounded wait: bundle.stop() must block until the end of the kill
        stopped_during_invalidate.append(stopped.wait(WAIT))

def stop():
    bundle.stop()
    stopped.set()

ipopo.register_factory(bundle.get_bundle_context(), Stopped)
ipopo.instantiate("stopped-factory", "s", {})
killer = thread(ipopo.kill, "s")
wait_interleaved(in_invalidate)
join_all([killer, thread(stop)])
check(stopped_during_invalidate == [False], "bundle stopped during the kill")
fw.stop()
print("OK")
"""


# A finalizer runs in the thread dropping the last reference to its object: a waiting component freed by
# unregister_factory() while it holds the leaf lock must be able to read the registry
FINALIZER_SCRIPT = """
import weakref
from pelix.ipopo.decorators import get_factory_context
finalized = []

@ComponentFactory("waiting-factory")
class Waiting:
    pass

get_factory_context(Waiting).set_handler("missing.handler", None)
ipopo.register_factory(ctx, Waiting)
ref = weakref.ref(
    ipopo.instantiate("waiting-factory", "w", {}),
    lambda _: finalized.append(ipopo.is_registered_instance("w") or ipopo.get_instances()),
)
check(ipopo.get_waiting_components(), "w not waiting")
join_all([thread(ipopo.unregister_factory, "waiting-factory")])
check(finalized == [[]], f"finalizer result {finalized}")
fw.stop()
print("OK")
"""

# Thread A sets a field (@Property, @HiddenProperty or @Provides controller) of component "x1" while
# thread B, in a field callback holding a component lock, reads a field of the same factory: of "x1"
# itself ("one"), or of "x2" from a consumer of both ("two"). In "reader", A invalidates "x1" (its
# lock, then the consumer's one) while the consumer reads the field of "x1". In "same", A sets the field
# of "x1" to its current value while a callback of "x1" waits for A, like an @Invalidate joining a worker
# which sets a status field. The lock of "x1" is wrapped to tell when A holds it or is about to wait for
# it, i.e. while it holds what it took before.
# With the former lock per class field, "one" and "two" deadlocked, except hidden/two. The other cases
# are guards: "reader" against a getter taking the component lock, "same" against a setter taking it
# for the current value.
FIELD_SCRIPT = """
from pelix.ipopo.decorators import BindField, HiddenProperty, Property
kind, scenario = sys.argv[1:3]
if scenario == "same":
    new_value = True if kind == "controller" else 0
else:
    new_value = False if kind == "controller" else 42
in_bind = threading.Event()
a_done = threading.Event()
a_locking = threading.Event()

class SignalingLock:
    def __init__(self, lock):
        self.lock = lock
    def __enter__(self):
        if threading.current_thread().name == "A":
            # In "reader", B must read once A holds the lock, else a getter taking it would not block
            acquired = self.lock.acquire(False)
            a_locking.set()
            if acquired:
                return True
        return self.lock.__enter__()
    def __exit__(self, *args):
        return self.lock.__exit__(*args)

class X:
    def set_value(self, value):
        self._value = value
    def get_value(self):
        return self._value
    @BindField("_d")
    def bind_d(self, field, svc, ref):
        in_bind.set()
        if scenario == "same":
            check(a_done.wait(WAIT), "DEADLOCK")
        else:
            wait_interleaved(a_locking)
        self.get_value()

if kind != "controller":
    X = {"property": Property, "hidden": HiddenProperty}[kind]("_value", "value", 0)(X)
X = Requires("_d", "svc.d" if scenario in ("one", "same") else "svc.none", optional=True)(X)
X = Provides("svc.x", controller="_value" if kind == "controller" else None)(X)
X = ComponentFactory("X")(X)

@ComponentFactory("C")
@Requires("_xs", "svc.x", aggregate=True, optional=True)
@Requires("_d", "svc.d", optional=True)
class C:
    @BindField("_d")
    def bind_d(self, field, svc, ref):
        target = [x for x in self._xs if (x is x1) == (scenario == "reader")][0]
        in_bind.set()
        wait_interleaved(a_locking)
        target.get_value()

ipopo.register_factory(ctx, X)
ipopo.register_factory(ctx, C)
x1 = ipopo.instantiate("X", "x1", {})
if scenario not in ("one", "same"):
    ipopo.instantiate("X", "x2", {})
    ipopo.instantiate("C", "c", {})
stored = ipopo._IPopoService__instances["x1"]
stored._lock = SignalingLock(stored._lock)

def run_a():
    wait_interleaved(in_bind)
    if scenario == "reader":
        ipopo.invalidate("x1")
    else:
        x1.set_value(new_value)
    a_done.set()

b = thread(ctx.register_service, "svc.d", object(), {}, name="B")
a = thread(run_a, name="A")
join_all([b, a])
if scenario != "reader":
    value = x1.get_value()
    check((value.reveal() if kind == "hidden" else value) == new_value, f"x1 value {value!r}")
fw.stop()
print("OK")
"""


# Two components whose @Validate read the details of each other, validated in parallel by two service
# registrations: the readers must not wait for the component lock held by the other callback
CROSS_DETAILS_SCRIPT = """
barrier = threading.Barrier(2)
seen = []

def make(factory, other, spec):
    @ComponentFactory(factory)
    @Requires("_dep", spec)
    class Reader:
        @Validate
        def validate(self, context):
            barrier.wait(WAIT)
            try:
                seen.append(ipopo.get_instance_details(other)["state"])
            except ValueError:
                pass
    return Reader

ipopo.register_factory(ctx, make("A", "b", "dep.a"))
ipopo.register_factory(ctx, make("B", "a", "dep.b"))
ipopo.instantiate("A", "a", {})
ipopo.instantiate("B", "b", {})
join_all([thread(ctx.register_service, spec, object(), {}) for spec in ("dep.a", "dep.b")])
check(state("a") == state("b") == StoredInstance.VALID, "not both valid")
check(len(seen) == 2, f"details read {seen}")
fw.stop()
print("OK")
"""

# The details read while other threads change the component (bindings, properties, failed validations,
# kills) raise no error but a ValueError for a killed component, and are well-formed
COHERENCE_SCRIPT = """
import logging, time
logging.disable(logging.CRITICAL)
# Switch threads often: the readers can then fall between two steps of a validation
sys.setswitchinterval(1e-6)
from pelix.framework import ServiceReference
from pelix.ipopo.decorators import Property
stop = threading.Event()
reads = []

@ComponentFactory("watched-factory")
@Requires("_single", "dep.single")
@Requires("_many", "dep.many", aggregate=True, optional=True)
@Property("_value", "value", 1)
class Watched:
    @Validate
    def validate(self, context):
        if self._value % 3 == 0:
            raise KeyError("refused")

def loop(action):
    while not stop.is_set():
        try:
            action()
        except ValueError:
            # Component killed meanwhile
            pass

def toggle(spec):
    def action():
        registrations = [ctx.register_service(spec, object(), {}) for _ in range(2)]
        for registration in registrations:
            registration.unregister()
    return action

values = iter(range(1, 1 << 30))

def reconfigure():
    ipopo.reconfigure("w", {"value": next(values)})
    # Let the readers see the ERRONEOUS state
    time.sleep(0.001)
    ipopo.retry_erroneous("w")

def restart():
    time.sleep(0.01)
    ipopo.kill("w")
    ipopo.instantiate("watched-factory", "w", {})

def read():
    details = ipopo.get_instance_details("w")
    error = details["error"]
    check(error is None or error["type"] == "builtins.KeyError", f"error {error}")
    dependencies = details["dependencies"]
    check(set(dependencies) == {"_single", "_many"}, f"dependencies {dependencies}")
    for info in dependencies.values():
        bindings = info["bindings"]
        check(all(isinstance(ref, ServiceReference) for ref in bindings), f"bindings {bindings}")
    check(len(dependencies["_single"]["bindings"]) <= 1, f"single bindings {dependencies}")
    check(int(details["properties"]["value"]) > 0, f"properties {details['properties']}")
    check(int(ipopo.get_instance_properties("w")["value"]) > 0, "properties")
    reads.append(details["state"])

ipopo.register_factory(ctx, Watched)
ipopo.instantiate("watched-factory", "w", {})
actions = (toggle("dep.single"), toggle("dep.many"), reconfigure, restart, read, read)
threads = [thread(loop, action) for action in actions]
time.sleep(WAIT)
# Read both states, bounded: the churn can miss the short ERRONEOUS periods for a while
deadline = time.monotonic() + JOIN_TIMEOUT
expected = {StoredInstance.ERRONEOUS, StoredInstance.VALID}
while not expected <= set(reads.copy()) and time.monotonic() < deadline:
    time.sleep(0.01)
stop.set()
join_all(threads)
check(StoredInstance.ERRONEOUS in reads and StoredInstance.VALID in reads, f"states read {set(reads)}")
fw.stop()
print("OK")
"""


# The properties of a component are read in thread R between its registry lookup and kill(), whose
# @Invalidate changes them: R must not return them. The registry lock is wrapped to stall R after its lookup
# until the @Invalidate
PROPS_AFTER_KILL_SCRIPT = """
from pelix.ipopo.decorators import Property
looked_up, invalidated, read_done = threading.Event(), threading.Event(), threading.Event()

class Stall:
    def __init__(self, lock):
        self.lock = lock

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *args):
        result = self.lock.__exit__(*args)
        if threading.current_thread().name == "R" and not looked_up.is_set():
            looked_up.set()
            invalidated.wait(WAIT)
        return result

@ComponentFactory("props-factory")
@Property("_status", "status", "running")
class Props:
    @Invalidate
    def invalidate(self, context):
        self._status = "stopped"
        invalidated.set()
        # Keep the component context until R has read it
        read_done.wait(WAIT)

ipopo.register_factory(ctx, Props)
ipopo.instantiate("props-factory", "p", {})
ipopo._IPopoService__registry_lock = Stall(ipopo._IPopoService__registry_lock)
results = []

def read():
    try:
        results.append(ipopo.get_instance_properties("p")["status"])
    except ValueError:
        results.append("killed")
    read_done.set()

r = thread(read, name="R")
wait_interleaved(looked_up)
ipopo.kill("p")
join_all([r])
check(invalidated.is_set(), "NOT INTERLEAVED")
check(results == ["killed"], f"properties read {results}")
fw.stop()
print("OK")
"""


def run_isolated(script: str, *args: str) -> str:
    """
    Runs the given script after SUBPROCESS_PRELUDE in a new interpreter

    :return: The script output: ``"OK"`` if all its checks held, else the reason of the failure
    """
    try:
        result = subprocess.run(
            [sys.executable, "-c", SUBPROCESS_PRELUDE + script, *args],
            check=False,
            cwd=Path(__file__).parents[2],
            capture_output=True,
            text=True,
            timeout=JOIN_TIMEOUT * 3,
        )
    except subprocess.TimeoutExpired:
        return "DEADLOCK"
    return (result.stdout + result.stderr if result.returncode else result.stdout).strip()


def lock_site(module: ModuleType, assignment: str) -> str:
    """
    Returns the creation site of a lock, as the recorder labels it

    :param module: Module creating the lock
    :param assignment: Start of the statement creating the lock
    :return: The site of the lock
    """
    filename = inspect.getsourcefile(module)
    assert filename is not None
    with open(filename, encoding="utf-8") as source:
        # The last match: the watched lock wrapper of instance.py creates its inner lock before the
        # plain lock of StoredInstance
        found = [line_no for line_no, line in enumerate(source, 1) if line.strip().startswith(assignment)]
    if not found:
        raise ValueError(f"{assignment} not found in {filename}")
    return "pelix/" + os.path.relpath(filename, PELIX_DIR).replace(os.sep, "/") + f":{found[-1]}"


# Locks of the iPOPO instances registry and of a component
INSTANCES_LOCK = lock_site(pelix.ipopo.core, "self.__instances_lock = ")
COMPONENT_LOCK = lock_site(pelix.ipopo.instance, "self._lock = ")


class LockOrderTest(unittest.TestCase):
    """
    instantiate() and unregister_factory() must not deadlock each other, nor a component and its
    dependency handlers
    """

    def setUp(self):
        self.deadlocked = False
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.context = self.framework.get_bundle_context()

    def tearDown(self):
        if self.deadlocked:
            # The blocked threads hold the iPOPO locks: stopping the framework would hang too
            return
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def test_instantiate_vs_unregister_factory(self):
        """
        Thread A instantiates a component whose @Validate (run while the instances lock is held)
        instantiates another one; thread B unregisters a factory at the same time.
        Events force the interleaving, the joins are bounded so a regression fails instead of hanging.
        """
        a_validating = threading.Event()
        b_in_unregister = threading.Event()
        context = self.framework.get_bundle_context()

        @decorators.ComponentFactory("validating-factory")
        class Validating:
            @decorators.Validate
            def validate(self, ctx):
                a_validating.set()
                b_in_unregister.wait(WAIT)
                with use_ipopo(ctx) as ipopo:
                    ipopo.instantiate("plain-factory", "b")

        @decorators.ComponentFactory("plain-factory")
        class Plain:
            pass

        @decorators.ComponentFactory("other-factory")
        class Other:
            pass

        class Listener:
            def handle_ipopo_event(self, event):
                if event.get_kind() == IPopoEvent.UNREGISTERED and threading.current_thread().name == "B":
                    b_in_unregister.set()
                    a_validating.wait(WAIT)

        for cls in (Validating, Plain, Other):
            self.ipopo.register_factory(context, cls)
        self.ipopo.add_listener(Listener())

        thread_a = threading.Thread(
            name="A", target=self.ipopo.instantiate, args=("validating-factory", "a"), daemon=True
        )
        thread_b = threading.Thread(
            name="B", target=self.ipopo.unregister_factory, args=("other-factory",), daemon=True
        )
        thread_a.start()
        thread_b.start()
        thread_a.join(JOIN_TIMEOUT)
        thread_b.join(JOIN_TIMEOUT)
        self.deadlocked = thread_a.is_alive() or thread_b.is_alive()
        self.assertFalse(self.deadlocked, "deadlock between instantiate and unregister_factory")

    def _join(self, label, *threads):
        """
        Joins the threads with a bound: a deadlock fails the test instead of hanging it
        """
        deadline = time.monotonic() + JOIN_TIMEOUT
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        alive = any(thread.is_alive() for thread in threads)
        # Kept for tearDown() even if a later sub-test passes
        self.deadlocked |= alive
        self.assertFalse(alive, f"deadlock: {label}")

    def test_validate_after_injection(self):
        """
        Thread A registers the service required by a component and pauses in bind(), before the
        injection: its dependency handler already holds the service. Thread C then runs a
        check_lifecycle(), either through reconfigure() or through the arrival of the other
        required service. @Validate must not see an empty required field, whatever the kind of
        dependency handler.
        """
        for case, requires, two_deps in (
            ("reconfigure", decorators.Requires("_a", "reconfigure.a"), False),
            ("aggregate", decorators.Requires("_a", "aggregate.a", aggregate=True), False),
            ("map", decorators.RequiresMap("_a", "map.a", "key"), False),
            ("broadcast", decorators.RequiresBroadcast("_a", "broadcast.a", optional=False), False),
            ("other-dependency", decorators.Requires("_a", "other-dependency.a"), True),
        ):
            with self.subTest(case=case):
                self._check_validate_after_injection(case, requires, two_deps)

    def _check_validate_after_injection(self, case, requires, two_deps):
        spec_a, spec_b, name = f"{case}.a", f"{case}.b", f"component-{case}"
        fields = ("_a", "_b") if two_deps else ("_a",)
        empty = []
        a_binding, c_done = threading.Event(), threading.Event()

        class Consumer:
            @decorators.Validate
            def validate(self, ctx):
                # Not injected yet: None, or the empty dictionary of @RequiresMap
                empty.extend(field for field in fields if not getattr(self, field, None))

        requires(Consumer)
        if two_deps:
            decorators.Requires("_b", spec_b)(Consumer)
        decorators.ComponentFactory(f"factory-{case}")(Consumer)
        self.ipopo.register_factory(self.context, Consumer)
        self.ipopo.instantiate(f"factory-{case}", name)

        real_bind = StoredInstance.bind

        def bind(stored, *args):
            if threading.current_thread().name == "A":
                a_binding.set()
                c_done.wait(WAIT)
            return real_bind(stored, *args)

        def check():
            if two_deps:
                self.context.register_service(spec_b, object(), {})
            else:
                self.ipopo.reconfigure(name, {})
            c_done.set()

        with mock.patch.object(StoredInstance, "bind", bind):
            thread_a = threading.Thread(
                name="A",
                target=self.context.register_service,
                args=(spec_a, object(), {"key": "a"}),
                daemon=True,
            )
            thread_a.start()
            self.assertTrue(a_binding.wait(JOIN_TIMEOUT), "A never reached bind()")
            thread_c = threading.Thread(name="C", target=check, daemon=True)
            thread_c.start()
            self._join(case, thread_a, thread_c)

        self.assertEqual(empty, [], "@Validate called before the injection")
        self.assertEqual(self.ipopo.get_instance_details(name)["state"], StoredInstance.VALID)

    def test_broadcast_call_outside_lock(self):
        """
        A service called through a @RequiresBroadcast proxy waits for a thread which registers a
        service consumed by the caller component: the component lock must not be held during the
        call, or that thread can't inject the service before the call returns.
        """
        injected = []

        @decorators.ComponentFactory("broadcast-caller-factory")
        @decorators.RequiresBroadcast("_listeners", "probe.listener")
        @decorators.Requires("_other", "probe.other", optional=True)
        class Caller:
            @decorators.Bind
            def bind(self, svc, svc_ref):
                if svc_ref.get_property("objectClass") == ["probe.other"]:
                    injected.append(svc)

        context = self.context

        class Listener:
            def notify(self):
                registering = threading.Thread(
                    target=context.register_service, args=("probe.other", object(), {}), daemon=True
                )
                registering.start()
                # Bounded: with the component lock held by the caller, the registration
                # would only end after this call
                registering.join(CYCLE_TIMEOUT)

        self.ipopo.register_factory(self.context, Caller)
        caller = self.ipopo.instantiate("broadcast-caller-factory", "broadcast-caller")
        self.context.register_service("probe.listener", Listener(), {})

        self.assertTrue(caller._listeners.notify())
        self.assertEqual(len(injected), 1, "service not injected during the broadcast call")

    def test_component_vs_dependency_handler(self):
        """
        Thread W registers a required service: its dependency handler injects it, and pauses in
        bind(). Thread H holds the component lock and reaches a dependency handler, by
        instantiate() (update_bindings()), by the departure of another required service
        (unbind() then update_bindings()) or by get_instance_details() (get_bindings()).
        """
        for case, owner, method in (
            ("instantiate", None, "update_bindings"),
            ("departure", None, "update_bindings"),
            ("details", "SimpleDependency", "get_bindings"),
        ):
            with self.subTest(case=case):
                self._check_lock_cycle(case, owner, method)

    def _check_lock_cycle(self, case, owner, method):
        spec, name = f"{case}.dep", f"component-{case}"
        w_binding, h_waiting, h_holds = threading.Event(), threading.Event(), threading.Event()
        cycles = []

        class Consumer:
            pass

        decorators.Requires("_a", spec)(Consumer)
        if case == "departure":
            decorators.Requires("_other", f"{case}.other")(Consumer)
        decorators.ComponentFactory(f"factory-{case}")(Consumer)
        self.ipopo.register_factory(self.context, Consumer)

        if case == "instantiate":
            target, args = self.ipopo.instantiate, (f"factory-{case}", name)
        else:
            self.ipopo.instantiate(f"factory-{case}", name)
            if case == "departure":
                target, args = self.context.register_service(f"{case}.other", object(), {}).unregister, ()
            else:
                target, args = self.ipopo.get_instance_details, (name,)

        if owner is None:
            owner = StoredInstance
        else:
            # A previous framework uninstalled the handler bundles: take the class of the module
            # the current framework imported
            owner = getattr(sys.modules["pelix.ipopo.handlers.requires"], owner)

        real_bind = StoredInstance.bind
        real_hooked = getattr(owner, method)

        def bind(stored, *args):
            if threading.current_thread().name == "W":
                w_binding.set()
                h_holds.wait(WAIT)
                # H holds the component lock: if it waits for the dependency lock W holds, W gives
                # up, so that both threads end and the next tests can run
                if not stored.lock.acquire(timeout=CYCLE_TIMEOUT):
                    cycles.append(case)
                    raise RuntimeError(f"lock order cycle: {case}")
                stored.lock.release()
            return real_bind(stored, *args)

        def hook(obj, *args):
            if threading.current_thread().name == "H":
                h_waiting.set()
                w_binding.wait(WAIT)
                stored = obj if isinstance(obj, StoredInstance) else obj._ipopo_instance
                with stored.lock:
                    h_holds.set()
                    return real_hooked(obj, *args)
            return real_hooked(obj, *args)

        with mock.patch.object(StoredInstance, "bind", bind), mock.patch.object(owner, method, hook):
            thread_h = threading.Thread(name="H", target=target, args=args, daemon=True)
            thread_w = threading.Thread(
                name="W", target=self.context.register_service, args=(spec, object(), {}), daemon=True
            )
            if case == "instantiate":
                # W can only see the service once the component listens to it, then H waits for W
                # before taking the component lock
                thread_h.start()
                self.assertTrue(h_waiting.wait(JOIN_TIMEOUT), "H never reached the hook")
                thread_w.start()
            else:
                # H holds the component lock before the hook: W must get past check_event() first
                thread_w.start()
                self.assertTrue(w_binding.wait(JOIN_TIMEOUT), "W never reached bind()")
                thread_h.start()
            self._join(case, thread_h, thread_w)

        self.assertTrue(w_binding.is_set(), "W never reached bind()")
        self.assertTrue(h_holds.is_set(), "H never held the component lock")
        self.assertEqual(cycles, [], "lock order cycle between the component and its dependency handler")

    def test_registry_readers_vs_validate(self):
        """
        Reading the registry from an application thread must not deadlock with a @Validate calling
        iPOPO (reading it, or reconfiguring a component), nor the departure of a factory or of a handler
        factory with a @Validate reading the factories or the waiting components. kill() and invalidate()
        still deadlock with an instantiate() from @Validate: they hold the lock serializing the registry
        changes while waiting for the component, so that case is not tested.
        """
        for app_call, validate_call in (
            ("details", "get_instances"),
            ("details", "instantiate"),
            ("properties", "get_instances"),
            ("properties", "instantiate"),
            ("kill", "get_instances"),
            ("invalidate", "get_instances"),
            ("kill", "reconfigure"),
            ("invalidate", "reconfigure"),
            ("unregister", "factories"),
            ("handler", "waiting"),
        ):
            with self.subTest(app=app_call, validate=validate_call):
                self.assertEqual(run_isolated(D4_SCRIPT, app_call, validate_call), "OK")

    def test_readers_vs_component_lock(self):
        """
        The details of a component can be read from the callback of another one, whatever the threads
        and locks involved, and stay consistent while the component changes
        """
        for label, script in (
            ("cross details", CROSS_DETAILS_SCRIPT),
            ("coherence", COHERENCE_SCRIPT),
            ("properties after kill", PROPS_AFTER_KILL_SCRIPT),
        ):
            with self.subTest(label):
                self.assertEqual(run_isolated(script), "OK")

    def test_serialized_changes(self):
        """
        The registry changes stay serialized: concurrent instantiate() and kill() of components providing
        services to each other do not deadlock, a name cannot be reused during the kill of its component,
        a factory is neither used nor unregistered during its registration and a bundle stop waits for the
        end of the kill of one of its components. A finalizer run during a registry change can read the
        registry.
        """
        for label, script in (
            ("mutual providers", MUTUAL_PROVIDERS_SCRIPT),
            ("name reuse", NAME_REUSE_SCRIPT),
            ("factory registration", REGISTRATION_SCRIPT),
            ("bundle stop", BUNDLE_STOP_SCRIPT),
            ("finalizer", FINALIZER_SCRIPT),
        ):
            with self.subTest(label):
                self.assertEqual(run_isolated(script), "OK")

    def test_field_accessors(self):
        """
        Setting a field injected by iPOPO (@Property, @HiddenProperty, @Provides controller) must not
        deadlock with a field callback reading a field of the same factory, of the same component or of
        another one. A consumer callback reading a field of its provider must not deadlock with the
        invalidation of that provider either. Setting a field to its current value takes no lock.
        """
        for kind in ("property", "hidden", "controller"):
            for scenario in ("one", "two", "reader", "same"):
                with self.subTest(kind=kind, scenario=scenario):
                    self.assertEqual(run_isolated(FIELD_SCRIPT, kind, scenario), "OK")


class LockOrderRecorderTest(unittest.TestCase):
    """
    Checks the lock acquisition orders of the iPOPO life cycle, without needing a deadlock to happen
    """

    def setUp(self):
        # The recorder only tracks the locks created after it started: a framework left running by an
        # earlier test (e.g. a deadlocked one) would hide them
        self.assertFalse(FrameworkFactory.is_framework_running(), "a framework is still running")
        self.recorder = LockOrderRecorder()
        self.recorder.start()
        self.addCleanup(self.recorder.stop)
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.context = self.framework.get_bundle_context()
        self.ipopo = install_ipopo(self.framework)

    def tearDown(self):
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def find_cycle(self, kind: str, sites: list[str]) -> LockCycle | None:
        """
        Returns the first recorded cycle of the given kind involving the given sites (with repetitions)
        """
        for cycle in self.recorder.cycles():
            if cycle.kind == kind and all(cycle.sites.count(site) >= sites.count(site) for site in sites):
                return cycle
        return None

    def test_recorder_rules(self):
        """
        RLock re-entry, non-blocking and timed acquires add no edge; Condition.wait() restores the held
        levels and records the edge of its re-acquire; stop() restores the constructors imported by the
        Pelix modules and refuses an out-of-order stop
        """
        self.recorder.stop()
        natives = (threading.Lock, threading.RLock)

        def reentry(rlock, other, cond):
            with rlock, other, rlock:
                pass

        def not_waiting(**kwargs):
            def scenario(rlock, other, cond):
                with rlock, other:
                    pass
                with other:
                    self.assertTrue(rlock.acquire(**kwargs))
                    rlock.release()

            return scenario

        def wait_levels(rlock, other, cond):
            with rlock:
                with rlock:
                    cond.wait(0)
                # One level is still held: records rlock -> other
                with other:
                    pass
            with other, rlock:
                pass

        def wait_reacquire(rlock, other, cond):
            # The re-acquire of rlock with other held records other -> rlock
            with rlock, other:
                cond.wait(0)

        for label, scenario, has_cycle in (
            ("re-entry", reentry, False),
            ("non-blocking", not_waiting(blocking=False), False),
            ("timed", not_waiting(timeout=WAIT), False),
            ("wait levels", wait_levels, True),
            ("wait re-acquire", wait_reacquire, True),
        ):
            # Track the locks created by this test module
            with (
                self.subTest(label),
                mock.patch("tests.lock_order.PELIX_DIR", os.path.dirname(__file__) + os.sep),
            ):
                recorder = LockOrderRecorder()
                recorder.start()
                rlock = threading.RLock()
                other = threading.RLock()
                recorder.stop()
                scenario(rlock, other, threading.Condition(rlock))
                self.assertEqual(bool(recorder.cycles()), has_cycle)

        with self.subTest("module attribute"):
            recorder = LockOrderRecorder()
            recorder.start()
            # As a "from threading import RLock" in a Pelix module imported while started
            module = ModuleType("lock_order_probe")
            module.__file__ = PELIX_DIR + "lock_order_probe.py"
            module.RLock = threading.RLock
            with mock.patch.dict(sys.modules, {module.__name__: module}):
                recorder.stop()
            self.assertIs(module.RLock, natives[1])

        with self.subTest("out-of-order stop"):
            first, second = LockOrderRecorder(), LockOrderRecorder()
            first.start()
            second.start()
            self.assertRaises(RuntimeError, first.stop)
            second.stop()
            first.stop()
            self.assertEqual((threading.Lock, threading.RLock), natives)

    def test_life_cycle(self):
        """
        Instantiation, service events and kill of a provider and its consumer.
        A single thread is enough: the recorder sees the orders without needing a deadlock.
        """

        @decorators.ComponentFactory("provider-factory")
        @decorators.Provides("lock.order.provided")
        @decorators.Requires("_dep", "lock.order.dep")
        class Provider:
            pass

        @decorators.ComponentFactory("consumer-factory")
        @decorators.Requires("_svc", "lock.order.provided", aggregate=True, optional=True)
        class Consumer:
            pass

        for cls in (Provider, Consumer):
            self.ipopo.register_factory(self.context, cls)

        for idx in range(2):
            self.ipopo.instantiate("consumer-factory", f"consumer-{idx}")
            self.ipopo.instantiate("provider-factory", f"provider-{idx}")
            reg = self.context.register_service("lock.order.dep", object(), {})
            reg.set_properties({"rank": 1})
            reg.unregister()
            self.ipopo.kill(f"provider-{idx}")
            self.ipopo.kill(f"consumer-{idx}")

        self.recorder.assert_no_cycle()

    def test_waiting_list_vs_instantiate(self):
        """
        The waiting list instantiates its components from the REGISTERED event of their factory, while
        instantiate() takes the instances lock then the factories lock: no cycle without any callback
        """
        waiting_bundle = self.context.install_bundle("pelix.ipopo.waiting")
        waiting_bundle.start()
        svc_ref = self.context.get_service_reference(IPopoWaitingList)
        assert svc_ref is not None
        waiting = self.context.get_service(svc_ref)

        @decorators.ComponentFactory("late-factory")
        class Late:
            pass

        @decorators.ComponentFactory("other-factory")
        class Other:
            pass

        self.ipopo.register_factory(self.context, Other)
        waiting.add("late-factory", "late")
        self.ipopo.register_factory(self.context, Late)
        self.assertTrue(self.ipopo.is_registered_instance("late"))
        self.ipopo.instantiate("other-factory", "other")
        # Framework.stop() hides the iPOPO service first: the waiting list could not remove its listener
        waiting_bundle.stop()

        self.recorder.assert_no_cycle()

    def test_mutation_in_callback(self):
        """
        A @Validate instantiating a component and an @Invalidate killing it, both run on a service
        event, close a cycle with kill() (cycle class 1 of the threading reference card)
        """

        @decorators.ComponentFactory("parent-factory")
        @decorators.Requires("_dep", "lock.order.dep")
        class Parent:
            @decorators.Validate
            def validate(self, context):
                with use_ipopo(context) as ipopo:
                    ipopo.instantiate("child-factory", "child")

            @decorators.Invalidate
            def invalidate(self, context):
                with use_ipopo(context) as ipopo:
                    ipopo.kill("child")

        @decorators.ComponentFactory("child-factory")
        class Child:
            pass

        for cls in (Parent, Child):
            self.ipopo.register_factory(self.context, cls)

        self.ipopo.instantiate("parent-factory", "parent")
        reg = self.context.register_service("lock.order.dep", object(), {})
        reg.unregister()
        self.ipopo.kill("parent")

        cycle = self.find_cycle("sites", [INSTANCES_LOCK, COMPONENT_LOCK])
        self.assertIsNotNone(cycle, "cycle not detected")
        assert cycle is not None
        report = cycle.format()
        self.assertIn(f"{COMPONENT_LOCK} -> {INSTANCES_LOCK}", report)
        # The first stack of that edge points at the callback
        self.assertIn('ipopo.instantiate("child-factory", "child")', report)

    def test_mutual_dependency(self):
        """
        Two components requiring each other's service, even optionally, close a cycle between their
        locks (cycle class 2 of the threading reference card)
        """

        @decorators.ComponentFactory("a-factory")
        @decorators.Provides("lock.order.a")
        @decorators.Requires("_b", "lock.order.b", optional=True)
        class A:
            pass

        @decorators.ComponentFactory("b-factory")
        @decorators.Provides("lock.order.b")
        @decorators.Requires("_a", "lock.order.a", optional=True)
        class B:
            pass

        for cls in (A, B):
            self.ipopo.register_factory(self.context, cls)

        self.ipopo.instantiate("a-factory", "a")
        self.ipopo.instantiate("b-factory", "b")
        self.ipopo.kill("a")

        self.assertIsNotNone(
            self.find_cycle("instances", [COMPONENT_LOCK, COMPONENT_LOCK]), "cycle not detected"
        )


class _EventHandler(logging.Handler):
    """
    Keeps the records and signals the first one
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []
        self.logged = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.logged.set()


class LockWaitDiagnosticTest(unittest.TestCase):
    """
    A long wait for the lock of a component logs the stacks once, without abandoning the wait
    """

    def test_long_wait(self):
        """
        A @Bind callback blocks while holding the component lock, another thread reconfigures the
        component: past the threshold, one warning with both stacks, then the wait completes
        """
        for threshold, expected in ((0.2, 1), (0, 0)):
            with self.subTest(threshold=threshold):
                self._check_long_wait(threshold, expected)

    def test_threshold_property(self):
        """
        Conversion of the framework property: absent or invalid values disable the diagnostic
        """
        for value, expected in (
            (None, 0.0),
            (2, 2.0),
            ("0.5", 0.5),
            (0, 0.0),
            (-1, -1.0),
            ("abc", 0.0),
            ("nan", 0.0),
            ([], 0.0),
            (math.inf, threading.TIMEOUT_MAX),
            (10**400, 0.0),
            (True, 0.0),
            (False, 0.0),
        ):
            with self.subTest(value=value):
                self.assertEqual(_parse_lock_wait_warning(value), expected)

    def test_rlock_methods(self):
        """
        The watched lock behaves as an RLock for the handlers using acquire() and release()
        """
        lock = _WatchedLock("watched", logging.getLogger("InstanceManager-watched"), 10)
        self.assertTrue(lock.acquire())
        self.assertTrue(lock.acquire(False))
        lock.release()
        lock.release()

        held = threading.Event()
        done = threading.Event()

        def hold():
            with lock:
                held.set()
                done.wait(JOIN_TIMEOUT)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        try:
            self.assertTrue(held.wait(JOIN_TIMEOUT))
            for blocking, timeout in ((False, -1), (True, 0.05)):
                with self.subTest(blocking=blocking, timeout=timeout):
                    self.assertFalse(lock.acquire(blocking, timeout))

            # Same errors as an RLock for the timeouts it refuses
            for blocking, timeout in ((True, -2), (False, 1)):
                with self.subTest(blocking=blocking, timeout=timeout):
                    with self.assertRaises(ValueError):
                        threading.RLock().acquire(blocking, timeout)
                    with self.assertRaises(ValueError):
                        lock.acquire(blocking, timeout)
        finally:
            done.set()
            holder.join(JOIN_TIMEOUT)

        self.assertTrue(lock.acquire(True, 1))
        lock.release()

        # Not copyable, as an RLock: a copy would share the inner lock
        for copier in (copy.copy, copy.deepcopy):
            with self.subTest(copier=copier.__name__):
                with self.assertRaises(TypeError):
                    copier(threading.RLock())
                with self.assertRaises(TypeError):
                    copier(lock)

    def test_diagnostic_failures(self):
        """
        A raising log filter neither abandons the wait nor leaks the lock, and the lock taken again
        while logging the diagnostic (on the waiting thread) is not watched: one warning only
        """
        for level, reenter in ((logging.WARNING, False), (logging.INFO, False), (logging.WARNING, True)):
            with self.subTest(level=logging.getLevelName(level), reenter=reenter):
                self._check_diagnostic_failure(level, reenter)

    def test_condition(self):
        """
        A Condition on the watched lock waits and is notified across threads, re-entry held before wait
        """
        lock = _WatchedLock("watched", logging.getLogger("InstanceManager-watched"), 10)
        condition = threading.Condition(lock)
        ready: list[bool] = []
        notified: list[bool] = []

        def waiter():
            with lock, condition:
                ready.append(True)
                notified.append(condition.wait_for(lambda: len(ready) > 1, JOIN_TIMEOUT))
                # Re-entry level restored after the wait
                lock.release()
                notified.append(lock._is_owned())
                lock.acquire()

        with condition:
            self.assertTrue(lock._is_owned())
        self.assertFalse(lock._is_owned())

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        deadline = time.monotonic() + JOIN_TIMEOUT
        while not ready and time.monotonic() < deadline:
            time.sleep(0.01)
        with condition:
            ready.append(True)
            condition.notify()
        thread.join(JOIN_TIMEOUT)
        self.assertFalse(thread.is_alive())
        self.assertEqual(notified, [True, True])

    def _check_diagnostic_failure(self, level: int, reenter: bool) -> None:
        logger = logging.getLogger(f"InstanceManager-diag-{level}-{reenter}")
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.addHandler(logging.NullHandler())
        lock = _WatchedLock("diag", logger, 0.05)
        logged: list[int] = []

        def diag_filter(record: logging.LogRecord) -> bool:
            logged.append(record.levelno)
            if record.levelno != level:
                return True
            if not reenter:
                raise ValueError("filter bug")
            # Waits for the holder: watched, it would log again, recursively
            with lock:
                return False

        logger.addFilter(diag_filter)
        holding = threading.Event()

        def hold():
            with lock:
                holding.set()
                time.sleep(0.2)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(holding.wait(JOIN_TIMEOUT))
        with lock:
            self.assertTrue(lock._is_owned())
        holder.join(JOIN_TIMEOUT)
        self.assertFalse(lock._is_owned())
        self.assertEqual(logged, [logging.WARNING, logging.INFO])

        # Released by the with statement
        taken: list[bool] = []
        other = threading.Thread(target=lambda: taken.append(lock.acquire(timeout=1)), daemon=True)
        other.start()
        other.join(JOIN_TIMEOUT)
        self.assertEqual(taken, [True])

    def _check_long_wait(self, threshold: float, expected: int) -> None:
        framework = FrameworkFactory.get_framework({IPOPO_LOCK_WAIT_WARNING: threshold})
        framework.start()
        handler = _EventHandler()
        logger = logging.getLogger("InstanceManager-watched")
        logger.addHandler(handler)
        try:
            ipopo = install_ipopo(framework)
            context = framework.get_bundle_context()
            in_bind = threading.Event()
            release = threading.Event()

            @decorators.ComponentFactory("watched-factory")
            @decorators.Requires("_svc", "test.lock_wait", optional=True)
            class Watched:
                @decorators.Bind
                def bind_blocking(self, svc, svc_ref):
                    in_bind.set()
                    release.wait(JOIN_TIMEOUT)

            ipopo.register_factory(context, Watched)
            ipopo.instantiate("watched-factory", "watched")

            holder = threading.Thread(
                name="holder",
                target=context.register_service,
                args=("test.lock_wait", object(), {}),
                daemon=True,
            )
            holder.start()
            self.assertTrue(in_bind.wait(JOIN_TIMEOUT))

            # The details readers don't take the component lock: reconfigure() does
            done: list[bool] = []
            waiter = threading.Thread(
                name="waiter",
                target=lambda: done.append(ipopo.reconfigure("watched", {}) is None),
                daemon=True,
            )
            waiter.start()

            # Past the threshold, the wait is still on
            self.assertEqual(handler.logged.wait(JOIN_TIMEOUT if expected else 1), bool(expected))
            self.assertTrue(waiter.is_alive())

            release.set()
            holder.join(JOIN_TIMEOUT)
            waiter.join(JOIN_TIMEOUT)
            self.assertFalse(waiter.is_alive() or holder.is_alive(), "wait not completed")
            self.assertEqual(done, [True])

            self.assertEqual(len(handler.records), expected)
            if expected:
                message = handler.records[0].getMessage()
                for part in (
                    "waiter",
                    "held by holder (",
                    "'watched'",
                    "reconfigure",
                    "bind_blocking",
                ):
                    self.assertIn(part, message)
                self.assertNotIn("unknown", message)
        finally:
            logger.removeHandler(handler)
            framework.stop()
            FrameworkFactory.delete_framework()


if __name__ == "__main__":
    unittest.main()
