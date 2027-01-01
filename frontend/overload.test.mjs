import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createOverloadWatch } from './overload.js';

/** Feeds `seconds` of a steady load in steps of 100 ms and returns the last answer. */
function feeder() {
    const watch = createOverloadWatch();
    let now = 0;
    return (load, seconds, running = true) => {
        let answer;
        for (let i = 0; i < seconds * 10; i += 1) answer = watch(load, running, (now += 100));
        return answer;
    };
}

test('a lasting high load is reported, a short one is not', () => {
    const feed = feeder();
    assert.equal(feed(95, 2), false);
    assert.equal(feed(30, 0.1), false);
    assert.equal(feed(95, 2), false);
    assert.equal(feed(95, 2), true);
});

test('the report stays until the load has been well below the limit for a while', () => {
    const feed = feeder();
    feed(100, 4);
    assert.equal(feed(70, 10), true);
    assert.equal(feed(20, 2), true);
    assert.equal(feed(20, 2), false);
});

test('stopping ends the report, and a missing load is none', () => {
    const feed = feeder();
    feed(100, 4);
    assert.equal(feed(100, 0.1, false), false);
    assert.equal(feed(100, 2), false);
    assert.equal(feed(undefined, 5), false);
});
