#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Lock order recorder for the tests: finds the cycles in the order in which the threads acquire the
Pelix locks, even when no deadlock happened during the test.

While a recorder is started, ``threading.Lock()`` and ``threading.RLock()`` return wrappers when they
are called from a module of the ``pelix`` package. Each wrapper is labelled by its creation site (file
and line) and records, for each acquisition which waits without a timeout, an edge from every other lock the thread already
holds. The recorder then reports:

* the cycles between creation sites (as Linux lockdep does with lock classes): two threads taking
  locks of those sites in the recorded orders can deadlock, even if they never did;
* the cycles between lock instances which go through several locks of the same site (e.g. the locks of
  two components), which a graph of sites can't see.

Limits:

* locks created before the recorder started, or through a name imported with
  ``from threading import RLock`` before it started, are not tracked;
* waits on events, conditions or thread joins are not locks and are not seen;
* a lock released by another thread than its owner is not supported;
* gate locks are not modelled: two orders only ever taken under a common lock are still a cycle;
* ``os.fork()`` is not supported: the child inherits the recorder lock, maybe held by a lost thread.

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 3.3.0

..

    Copyright 2026 Thomas Calmant

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""

import _thread
import dataclasses
import os
import sys
import threading
import traceback
from collections.abc import Callable, Iterable
from typing import Any

import pelix

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------

# Only the locks created by the framework code are tracked
PELIX_DIR = os.path.dirname(os.path.abspath(pelix.__file__)) + os.sep

# Frames kept in the sample stack of an edge
STACK_DEPTH = 16

# Edges printed for an instance cycle
MAX_PRINTED_EDGES = 8


@dataclasses.dataclass
class LockEdge:
    """
    First recorded acquisition of a lock while another one was held
    """

    held: str
    """ Creation site of the held lock """

    acquired: str
    """ Creation site of the acquired lock """

    thread: str
    """ Name of the thread which did it first """

    stack: traceback.StackSummary
    """ Stack of that first acquisition """

    count: int = 1
    """ Number of times it was recorded """

    def format(self) -> str:
        """
        Formats the edge and its sample stack
        """
        stack = "".join(self.stack.format())
        return (
            f"  {self.held} -> {self.acquired} (thread {self.thread}, {self.count} times), first at:\n{stack}"
        )


@dataclasses.dataclass
class LockCycle:
    """
    A strongly connected set of locks: each one is acquired, directly or not, while another holds it
    """

    kind: str
    """ "sites" for a cycle between creation sites, "instances" for one between lock instances """

    sites: list[str]
    """ Creation sites of the locks in the cycle, with one entry per lock for an instance cycle """

    edges: list[LockEdge]
    """ Recorded edges inside the cycle """

    def format(self) -> str:
        """
        Formats the cycle, its locks and its edges
        """
        lines = [f"Lock order cycle between {self.kind}:"]
        lines.extend(f"  {site}" for site in self.sites)
        lines.append("Edges:")
        lines.extend(edge.format() for edge in self.edges[:MAX_PRINTED_EDGES])
        if len(self.edges) > MAX_PRINTED_EDGES:
            lines.append(f"  ... and {len(self.edges) - MAX_PRINTED_EDGES} more edges")
        return "\n".join(lines)


class _TrackedLock:
    """
    Wrapper of a lock which tells the recorder about its acquisitions
    """

    def __init__(self, recorder: "LockOrderRecorder", lock: Any, site: str) -> None:
        self._recorder = recorder
        self._lock = lock
        self.site = site

    def __repr__(self) -> str:
        return f"<tracked {self._lock!r} from {self.site}>"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._lock, name)

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking and timeout < 0:
            # A non-blocking or timed attempt can't wait forever, so it can't close a cycle
            self._recorder._before_acquire(self)
        acquired = self._lock.acquire(blocking, timeout)
        if acquired:
            self._recorder._held().append(self)
        return acquired

    def release(self) -> None:
        self._lock.release()
        self._recorder._forget(self)

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *args: object) -> None:
        self.release()


class _TrackedRLock(_TrackedLock):
    """
    Wrapper of a re-entrant lock, with the methods threading.Condition uses to wait on it
    """

    def _is_owned(self) -> bool:
        return self._lock._is_owned()

    def _release_save(self) -> Any:
        state = self._lock._release_save()
        self._recorder._forget(self, all_levels=True)
        return state

    def _acquire_restore(self, state: Any) -> None:
        self._recorder._before_acquire(self)
        self._lock._acquire_restore(state)
        # Restore as many levels as were released
        self._recorder._held().extend([self] * state[0])


class LockOrderRecorder:
    """
    Records the order of acquisition of the Pelix locks created while it is started.

    Start it before creating the framework, e.g. in ``setUp()``::

        self.recorder = LockOrderRecorder()
        self.recorder.start()
        self.addCleanup(self.recorder.stop)

    then call ``assert_no_cycle()`` at the end of the test.
    """

    def __init__(self) -> None:
        # The recorder's own lock must not be tracked
        self.__lock = _thread.allocate_lock()
        self.__local = threading.local()
        self.__originals: tuple[Callable[..., Any], Callable[..., Any]] | None = None
        self.__wrappers: tuple[Callable[..., Any], Callable[..., Any]] | None = None
        # (held, acquired) -> first edge, by lock instance and by creation site
        self.__instance_edges: dict[tuple[_TrackedLock, _TrackedLock], LockEdge] = {}
        self.__site_edges: dict[tuple[str, str], LockEdge] = {}

    def start(self) -> None:
        """
        Replaces the lock constructors of the threading module
        """
        if self.__originals is not None:
            return

        self.__originals = (threading.Lock, threading.RLock)
        self.__wrappers = (
            self.__wrap_factory(threading.Lock, _TrackedLock),
            self.__wrap_factory(threading.RLock, _TrackedRLock),
        )
        threading.Lock, threading.RLock = self.__wrappers  # type: ignore[misc]

    def stop(self) -> None:
        """
        Restores the lock constructors, in the threading module and in the Pelix modules which imported
        them meanwhile. The locks created meanwhile are still tracked.

        :raise RuntimeError: A recorder started after this one is still running
        """
        if self.__originals is None or self.__wrappers is None:
            return

        if (threading.Lock, threading.RLock) != self.__wrappers:
            # Restoring now would leave the wrappers of the other recorder installed after its stop
            raise RuntimeError("Lock order recorders must be stopped in the reverse order of their start")

        threading.Lock, threading.RLock = self.__originals  # type: ignore[misc]
        restore = {id(wrapper): original for wrapper, original in zip(self.__wrappers, self.__originals)}
        for module in list(sys.modules.values()):
            # Names bound by a "from threading import RLock" run while started
            if (getattr(module, "__file__", None) or "").startswith(PELIX_DIR):
                for name, value in list(vars(module).items()):
                    if id(value) in restore:
                        setattr(module, name, restore[id(value)])
        self.__originals = self.__wrappers = None

    def __wrap_factory(self, factory: Callable[..., Any], wrapper: type[_TrackedLock]) -> Callable[..., Any]:
        """
        Returns a lock constructor which wraps the locks created by the Pelix code
        """

        def create(*args: Any, **kwargs: Any) -> Any:
            lock = factory(*args, **kwargs)
            caller = sys._getframe(1)
            filename = caller.f_code.co_filename
            if not filename.startswith(PELIX_DIR):
                # threading.Condition and Event create their own locks: they must stay native
                return lock

            site = f"pelix/{os.path.relpath(filename, PELIX_DIR)}:{caller.f_lineno}"
            return wrapper(self, lock, site.replace(os.sep, "/"))

        return create

    def _held(self) -> list[_TrackedLock]:
        """
        Returns the locks held by the current thread, in acquisition order
        """
        try:
            return self.__local.held
        except AttributeError:
            held = self.__local.held = []
            return held

    def _forget(self, lock: _TrackedLock, all_levels: bool = False) -> None:
        """
        Removes the last (or every) acquisition of the lock by the current thread
        """
        held = self._held()
        for idx in range(len(held) - 1, -1, -1):
            if held[idx] is lock:
                del held[idx]
                if not all_levels:
                    return

    def _before_acquire(self, lock: _TrackedLock) -> None:
        """
        Records an edge from each lock held by the current thread to the one it waits for
        """
        held = self._held()
        if not held or any(other is lock for other in held) or getattr(self.__local, "busy", False):
            # Nothing held, or re-entrant acquisition: it can't wait. Busy: a GC finalizer taking a
            # tracked lock while this thread holds the non-reentrant recorder lock
            return

        seen: set[int] = set()
        self.__local.busy = True
        try:
            with self.__lock:
                for other in held:
                    if id(other) in seen:
                        continue
                    seen.add(id(other))
                    self.__add_edge(self.__instance_edges, (other, lock), other, lock)
                    self.__add_edge(self.__site_edges, (other.site, lock.site), other, lock)
        finally:
            self.__local.busy = False

    @staticmethod
    def __add_edge(edges: dict[Any, LockEdge], key: Any, held: _TrackedLock, acquired: _TrackedLock) -> None:
        """
        Counts an edge, keeping the stack of its first occurrence
        """
        edge = edges.get(key)
        if edge is not None:
            edge.count += 1
        else:
            # Drop the frames of the recorder and of the wrappers
            frames = [
                frame
                for frame in traceback.extract_stack(limit=STACK_DEPTH + 5)
                if frame.filename != __file__
            ]
            stack = traceback.StackSummary.from_list(frames[-STACK_DEPTH:])
            edges[key] = LockEdge(held.site, acquired.site, threading.current_thread().name, stack)

    def site_edges(self) -> list[LockEdge]:
        """
        Returns the first recorded edge between each pair of creation sites
        """
        self.__local.busy = True
        try:
            with self.__lock:
                return list(self.__site_edges.values())
        finally:
            self.__local.busy = False

    def cycles(self) -> list[LockCycle]:
        """
        Returns the cycles found in the recorded acquisition orders
        """
        self.__local.busy = True
        try:
            with self.__lock:
                site_edges = dict(self.__site_edges)
                instance_edges = dict(self.__instance_edges)
        finally:
            self.__local.busy = False

        result: list[LockCycle] = []

        # Cycles between creation sites, ignoring the edges between two locks of the same site
        cross_site = {key: edge for key, edge in site_edges.items() if key[0] != key[1]}
        for component in _strongly_connected(cross_site):
            edges = [
                edge
                for (held, acquired), edge in cross_site.items()
                if held in component and acquired in component
            ]
            result.append(LockCycle("sites", sorted(component), edges))

        # Cycles between instances which a graph of sites can't show
        for component in _strongly_connected(instance_edges):
            sites = [lock.site for lock in component]
            if len(set(sites)) == len(sites):
                # Each lock has its own site: the cycle is already in the graph of sites
                continue
            edges = [
                edge
                for (held, acquired), edge in instance_edges.items()
                if held in component and acquired in component
            ]
            result.append(LockCycle("instances", sorted(sites), edges))

        return result

    def assert_no_cycle(self) -> None:
        """
        Raises an AssertionError describing the cycles found, if any
        """
        found = self.cycles()
        if found:
            raise AssertionError("\n\n".join(cycle.format() for cycle in found))


def _strongly_connected(edges: Iterable[tuple[Any, Any]]) -> list[set[Any]]:
    """
    Returns the strongly connected components with more than one node of a directed graph
    (iterative Tarjan algorithm)

    :param edges: The (from, to) edges of the graph
    :return: The sets of nodes of each component which holds a cycle
    """
    graph: dict[Any, list[Any]] = {}
    for start, end in edges:
        graph.setdefault(start, []).append(end)
        graph.setdefault(end, [])

    index: dict[Any, int] = {}
    low: dict[Any, int] = {}
    stack: list[Any] = []
    on_stack: set[Any] = set()
    result: list[set[Any]] = []

    for root, root_successors in graph.items():
        if root in index:
            continue

        # Each work item is a node and the iterator over its successors
        work = [(root, iter(root_successors))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, successors = work[-1]
            for successor in successors:
                if successor not in index:
                    index[successor] = low[successor] = len(index)
                    stack.append(successor)
                    on_stack.add(successor)
                    work.append((successor, iter(graph[successor])))
                    break
                if successor in on_stack:
                    low[node] = min(low[node], index[successor])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    component = set()
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        component.add(member)
                        if member is node:
                            break
                    if len(component) > 1:
                        result.append(component)

    return result
