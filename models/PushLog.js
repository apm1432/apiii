const mongoose = require('mongoose');
// One document per web push; one item per repo.
const item = new mongoose.Schema({ repo: String, branch: String, status: String, error: String, url: String,
    beforeTree: String, afterTree: String, files: [String], revertUrl: String, revertedAt: Date }, { _id: false });
const schema = new mongoose.Schema({ userId: { type: String, index: true }, account: String, source: String, message: String, items: [item] }, { timestamps: true });
module.exports = mongoose.models.PushLog || mongoose.model('PushLog', schema);
