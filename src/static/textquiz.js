(function () {
  function parse(text) {
    let title = "Nytt quiz", roundTitle = "", currentRound;
    const rounds = [];
    let count = 0;
    const lines = text.split(/\r\n|\n|\r/);
    for (const [index, raw] of lines.entries()) {
      const line = raw.trim();
      const where = `Rad ${index + 1}:`;
      if (!line) continue;
      if (/^Titel:/i.test(line)) {
        title = line.slice(6).trim() || "Nytt quiz";
        continue;
      }
      if (line.startsWith("#")) {
        roundTitle = line.slice(1).trim();
        currentRound = undefined;
        continue;
      }

      const separator = raw.includes("\t") ? "\t" : raw.includes("|") ? "|" : ";";
      const [q, right, wrong1, wrong2, wrong3, fact, ...extra] = raw.split(separator).map((field) => field.trim());
      if (!q || !right || !wrong1) {
        throw new Error(`${where} det behövs minst en fråga, ett rätt svar och ett fel alternativ.`);
      }
      if (extra.some(Boolean)) throw new Error(`${where} det får finnas högst sex fält.`);
      const options = [right, wrong1, wrong2, wrong3].filter(Boolean);
      if (new Set(options.map((option) => option.toLowerCase())).size !== options.length) {
        throw new Error(`${where} två alternativ är likadana.`);
      }
      if (++count > 200) throw new Error(`${where} ett quiz får ha högst 200 frågor.`);

      if (!currentRound) {
        currentRound = { title: roundTitle || `Runda ${rounds.length + 1}`,
          type: "trivia", instruction: "Svara på frågan", questions: [] };
        rounds.push(currentRound);
      }
      const question = { q, options };
      if (fact) question.fact = fact;
      currentRound.questions.push(question);
    }
    if (!count) throw new Error("Hittade inga frågor.");
    return { title, rounds };
  }

  window.TextQuiz = { parse };
})();
