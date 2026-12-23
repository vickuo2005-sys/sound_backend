const assert = require('node:assert/strict');
const visuals = require('../../static/dashboard_map_visuals.js');
const geometry = require('../../static/dashboard_node_geometry.js');
const {createMapAlertDisplay} = require('../../static/dashboard_live_map_patch.js');

const now = Date.parse('2026-10-06T00:00:30Z');
const iso = value => new Date(value).toISOString();
const nodes = [
    {device_id:'node_A01',status:'online',marker_latitude:25.0,marker_longitude:121.0},
    {device_id:'node_A02',status:'online',marker_latitude:25.001,marker_longitude:121.001}
];
const lateOccurrence = now - 23000;
const expiresAt = now + 7000;

// Keep Simulation Lab/shared visual timing unchanged, but live operator markers
// must not add almost another second after the backend has delivered a position.
assert.equal(visuals.MOTION_DURATION_MS, 850);
assert(visuals.LIVE_MOTION_DURATION_MS > 0 && visuals.LIVE_MOTION_DURATION_MS <= 250,
    `live marker motion is too slow: ${visuals.LIVE_MOTION_DURATION_MS} ms`);

const acceptedLateEvent = {
    event_id:'late-event',
    device_id:'node_A01',
    timestamp:iso(lateOccurrence),
    classification:{model_label:'Drone',is_target:true},
    alert_accepted_in_time:true,
    alert_expires_at:iso(expiresAt)
};
assert.equal(geometry.buildGeometries({nodes,groups:[],events:[acceptedLateEvent],now}).length,1,
    'backend-accepted late events stay visible through alert_expires_at');

assert.equal(geometry.buildGeometries({nodes,groups:[],events:[{
    ...acceptedLateEvent,
    event_id:'rejected-event',
    alert_accepted_in_time:false
}],now}).length,0,'backend-rejected events must not be revived by the frontend');

assert.equal(geometry.buildGeometries({nodes,groups:[],events:[{
    ...acceptedLateEvent,
    event_id:'expired-event',
    alert_expires_at:iso(now-1)
}],now}).length,0,'accepted alerts disappear after backend alert_expires_at');

const acceptedLateGroup = {
    id:'late-group',
    status:'ACTIVE',
    label:'Drone',
    first_event_time:iso(lateOccurrence-1000),
    last_event_time:iso(lateOccurrence),
    region_updated_at:iso(now-1000),
    reporting_device_ids:['node_A01','node_A02'],
    active_device_ids:['node_A01','node_A02'],
    alert_accepted_in_time:true,
    alert_expires_at:iso(expiresAt)
};
const lateGroupGeometry = geometry.buildGeometries({nodes,groups:[acceptedLateGroup],events:[],now});
assert.equal(lateGroupGeometry.length,1);
assert.equal(lateGroupGeometry[0].kind,'line');
assert.equal(lateGroupGeometry[0].expiresAt,expiresAt,
    'renderer expiry follows the backend alert contract, not sound occurrence + 15s');

assert.equal(geometry.buildGeometries({nodes,groups:[{...acceptedLateGroup,status:'CLOSED'}],events:[],now}).length,0,
    'closed groups are never revived even with a future alert expiry');

// Backward compatibility: payloads without the new timing fields retain the
// previous 15-second occurrence-time fallback.
assert.equal(geometry.buildGeometries({nodes,groups:[],events:[{
    event_id:'legacy-late',device_id:'node_A01',timestamp:iso(lateOccurrence),
    classification:{model_label:'Drone',is_target:true}
}],now}).length,0,'old payloads keep the legacy freshness fallback');

const display = createMapAlertDisplay();
const shortEvent = {...acceptedLateEvent, alert_expires_at:iso(now+10)};
assert.equal(display.present('event', shortEvent.event_id, shortEvent, now, false), shortEvent,
    'a hidden map must not start the minimum visible duration');
const firstDisplay = display.present('event', shortEvent.event_id, shortEvent, now, true);
assert.equal(firstDisplay.alert_expires_at, iso(now+2000), 'a 10 ms remainder gets two seconds of map visibility');
assert.equal(display.present('event', shortEvent.event_id, {...shortEvent}, now+1000, true).alert_expires_at, iso(now+2000),
    'receiving the same event again does not restart its hold');
assert.equal(geometry.buildGeometries({nodes,events:[firstDisplay],now:now+1999}).length,1);
display.prune(now+2001);
assert.equal(display.present('event', shortEvent.event_id, shortEvent, now+2001, true), shortEvent,
    'a polling replay cannot revive an expired event');
assert.equal(shortEvent.alert_expires_at, iso(now+10), 'the canonical event must retain its backend expiry');

const rejected = {...shortEvent,event_id:'rejected',alert_accepted_in_time:false};
assert.equal(display.present('event', rejected.event_id, rejected, now, true), rejected);
const normal = {...acceptedLateEvent,event_id:'normal'};
assert.equal(display.present('event', normal.event_id, normal, now, true), normal);
assert.equal(display.present('event', normal.event_id, normal, expiresAt-1, true), normal,
    'a warning displayed for longer than two seconds keeps the original expiry');
const shortGroup = {...acceptedLateGroup, alert_expires_at:iso(now+10)};
assert.equal(display.present('group', shortGroup.id, shortGroup, now, true).alert_expires_at, iso(now+2000));

console.log('Dashboard alert contract, two-second minimum, and live-map latency guards passed');
