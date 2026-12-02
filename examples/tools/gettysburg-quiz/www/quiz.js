/* Five questions; answers are saved in localStorage (homebase keeps each user's copy). */
const QUESTIONS = [
  ["When did Lincoln give the address?", ["November 19, 1863", "July 4, 1776", "April 9, 1865"], 0],
  ["'Four score and seven years' is how many years?", ["47", "87", "107"], 1],
  ["What does Lincoln say the nation was 'dedicated to'?", ["the proposition that all men are created equal", "westward expansion", "the rule of law"], 0],
  ["What does he say the world 'can never forget'?", ["what we say here", "what they did here", "the cost of the war"], 1],
  ["Government 'of the people, by the people, for the people' shall not...", ["be divided", "perish from the earth", "be forgotten"], 1],
];
const KEY = "gettysburg-quiz";
const state = JSON.parse(localStorage.getItem(KEY) || "{}");
const list = document.getElementById("questions");
const score = document.getElementById("score");

function save() { localStorage.setItem(KEY, JSON.stringify(state)); }

function render() {
  list.replaceChildren();
  let right = 0;
  QUESTIONS.forEach(([q, choices, answer], i) => {
    const li = document.createElement("li");
    li.append(q);
    choices.forEach((text, c) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "choice"; b.textContent = text;
      if (state[i] !== undefined) {
        b.disabled = true;
        if (c === answer) b.classList.add("right");
        else if (c === state[i]) b.classList.add("wrong");
      }
      b.addEventListener("click", () => { state[i] = c; save(); render(); });
      li.append(b);
    });
    if (state[i] === answer) right += 1;
    list.append(li);
  });
  score.textContent = `${right} of ${QUESTIONS.length} right`;
}

document.getElementById("reset").addEventListener("click", () => {
  Object.keys(state).forEach((k) => delete state[k]); save(); render();
});
render();
