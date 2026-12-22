const mongoose = require('mongoose');

// One student's Mock Test progress (state) and leaderboard rows.
// state = null means: not copied from the old Google Sheet yet.
const schema = new mongoose.Schema({
    userKey: { type: String, required: true, unique: true },
    displayName: { type: String, default: '' },
    state: { type: String, default: null },
    rows: { type: Array, default: [] }
}, { timestamps: true });

module.exports = mongoose.model('MockState', schema);
