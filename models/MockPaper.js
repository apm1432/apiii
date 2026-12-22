const mongoose = require('mongoose');

// One Mock Test paper. The paper is kept as a JSON string (question keys can be anything).
const schema = new mongoose.Schema({
    paperId: { type: String, required: true, unique: true },
    json: { type: String, required: true }
}, { timestamps: true });

module.exports = mongoose.model('MockPaper', schema);
